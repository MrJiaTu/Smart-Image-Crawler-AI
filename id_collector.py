"""
Unified ID Collector
=====================

Solves the problem of multiple modules redundantly scanning directories
to collect downloaded image IDs. Provides a unified interface for
collecting, caching, and querying downloaded image IDs.
"""

import os
import json
import logging
from typing import Dict, Set, List, Optional
from pathlib import Path
from threading import Lock

from storage import get_storage

logger = logging.getLogger(__name__)


class IDCollector:
    """Centralised collector for downloaded image IDs."""

    IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

    def __init__(self, output_dir: str):
        self.output_dir = Path(output_dir)
        self._global_ids: Set[str] = set()
        self._category_ids: Dict[str, Set[str]] = {}
        self._json_ids: Set[str] = set()
        self._lock = Lock()
        self._scanned = False

    def scan_all(self, force: bool = False) -> None:
        """Scan all sources to collect IDs."""
        if self._scanned and not force:
            return

        with self._lock:
            logger.info("Scanning downloaded image IDs...")
            self._scan_directory()
            self._load_json_ids()
            self._global_ids.update(self._json_ids)
            self._scanned = True
            logger.info(
                "Scan complete: %d global IDs, %d categories",
                len(self._global_ids), len(self._category_ids),
            )

    def _scan_directory(self) -> None:
        """Scan output directory for image files."""
        if not self.output_dir.exists():
            return

        scanned_categories: Set[str] = set()
        for category_dir in self.output_dir.iterdir():
            if not category_dir.is_dir():
                continue
            if category_dir.name.startswith(".") or category_dir.name == ".evaluations":
                continue

            category_name = category_dir.name
            scanned_categories.add(category_name)
            category_ids: Set[str] = set()

            for file_path in category_dir.iterdir():
                if (file_path.is_file()
                        and file_path.suffix.lower() in self.IMAGE_EXTENSIONS):
                    file_id = file_path.stem
                    if file_id:
                        self._global_ids.add(file_id)
                        category_ids.add(file_id)

            # Write an empty set even for empty directories: a category
            # cleared on disk must reset its count to zero; stale IDs would
            # inflate the count (_global_ids keeps history for deduplication)
            self._category_ids[category_name] = category_ids
            logger.debug("  %s: %d images", category_name, len(category_ids))

        # Drop categories no longer present on disk so stale counts
        # cannot hide the real gap
        for stale in [c for c in self._category_ids if c not in scanned_categories]:
            del self._category_ids[stale]

    def _load_json_ids(self) -> None:
        """Load historical IDs from the storage backend and backup files."""
        try:
            for platform, ids in get_storage().load_all_platform_ids().items():
                if ids:
                    self._json_ids.update(str(vid) for vid in ids)
                    logger.debug(
                        "  Loaded %d IDs from %s storage", len(ids), platform,
                    )
        except Exception as e:
            logger.warning("  Failed to load platform IDs from storage: %s", e)
        # External backup snapshot kept as plain JSON (read-only)
        self._load_ids_from_json(
            self.output_dir / ".pexels_backup.json", "pexels_backup",
        )

    def _load_ids_from_json(self, file_path: Path, source_name: str) -> None:
        if not file_path.exists():
            return
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            ids = data.get("downloaded_ids", [])
            if ids:
                self._json_ids.update(str(vid) for vid in ids)
                logger.debug("  Loaded %d IDs from %s", len(ids), source_name)
        except Exception as e:
            logger.warning("  Failed to load %s: %s", source_name, e)

    # ------------------------------------------------------------------ #
    #  Query interface                                                     #
    # ------------------------------------------------------------------ #

    def get_global_ids(self) -> Set[str]:
        self.scan_all()
        return self._global_ids.copy()

    def get_category_ids(self, category: str) -> Set[str]:
        self.scan_all()
        return self._category_ids.get(category, set()).copy()

    def get_all_category_ids(self) -> Dict[str, Set[str]]:
        self.scan_all()
        return {k: v.copy() for k, v in self._category_ids.items()}

    def get_category_image_count(self, category: str) -> int:
        self.scan_all()
        return len(self._category_ids.get(category, set()))

    def get_total_image_count(self) -> int:
        self.scan_all()
        return len(self._global_ids)

    def add_id(self, file_id: str, category: str = None) -> None:
        """Add a newly downloaded ID."""
        with self._lock:
            self._global_ids.add(file_id)
            if category:
                self._category_ids.setdefault(category, set()).add(file_id)

    def add_ids(self, file_ids: List[str], category: str = None) -> None:
        """Batch-add newly downloaded IDs."""
        with self._lock:
            self._global_ids.update(file_ids)
            if category:
                self._category_ids.setdefault(category, set()).update(file_ids)

    def is_downloaded(self, file_id: str) -> bool:
        self.scan_all()
        return file_id in self._global_ids

    def is_downloaded_in_category(self, file_id: str, category: str) -> bool:
        self.scan_all()
        return file_id in self._category_ids.get(category, set())

    # ------------------------------------------------------------------ #
    #  Persistence                                                         #
    # ------------------------------------------------------------------ #

    def save_to_json(self, file_path: Path) -> None:
        """Export IDs to a JSON file."""
        with self._lock:
            data = {
                "downloaded_ids": list(self._global_ids),
                "total_downloaded": len(self._global_ids),
                "categories": {k: list(v) for k, v in self._category_ids.items()},
            }
            tmp_path = file_path.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, file_path)
            logger.info("Saved %d IDs to %s", len(self._global_ids), file_path)

    def get_statistics(self) -> Dict:
        """Return summary statistics."""
        self.scan_all()
        category_stats = {}
        for cat, ids in self._category_ids.items():
            category_stats[cat] = {
                "count": len(ids),
                "ids": list(ids)[:10],
            }
        return {
            "total_ids": len(self._global_ids),
            "json_ids": len(self._json_ids),
            "categories": category_stats,
            "category_count": len(self._category_ids),
        }


# ------------------------------------------------------------------ #
#  Category progress tracker                                           #
# ------------------------------------------------------------------ #

class CategoryProgress:
    """Tracks per-category download progress towards targets."""

    def __init__(self, id_collector: IDCollector, images_per_category: int):
        self.id_collector = id_collector
        self.images_per_category = images_per_category
        self._category_counts: Dict[str, Dict] = {}

    def update_from_scan(self) -> None:
        """Refresh counts from the ID collector scan."""
        self.id_collector.scan_all()
        for cat, ids in self.id_collector.get_all_category_ids().items():
            self._category_counts[cat] = {"total": len(ids), "keywords": {}}

    def update_count(self, category: str, keyword: str, count: int) -> None:
        """Increment a category's download count."""
        if category not in self._category_counts:
            self._category_counts[category] = {"total": 0, "keywords": {}}
        self._category_counts[category]["total"] += count
        if keyword:
            kws = self._category_counts[category].get("keywords", {})
            kws[keyword] = kws.get(keyword, 0) + count
            self._category_counts[category]["keywords"] = kws

    def get_progress(self, category: str) -> Dict:
        if category not in self._category_counts:
            return {"total": 0, "target": self.images_per_category, "progress": 0.0}
        total = self._category_counts[category].get("total", 0)
        return {
            "total": total,
            "target": self.images_per_category,
            "progress": total / self.images_per_category if self.images_per_category else 0.0,
            "keywords": self._category_counts[category].get("keywords", {}),
        }

    def get_under_target_categories(self) -> List[str]:
        """Return category names below their target, sorted by gap."""
        under: List[str] = []
        for cat, data in self._category_counts.items():
            if data.get("total", 0) < self.images_per_category:
                under.append(cat)
        under.sort(
            key=lambda c: self.images_per_category
                          - self._category_counts[c].get("total", 0),
            reverse=True,
        )
        return under

    def get_progress_summary(self) -> str:
        """Return a formatted progress summary string."""
        lines: List[str] = []
        for cat, data in self._category_counts.items():
            total = data.get("total", 0)
            kw_count = len(data.get("keywords", {}))
            status = "✓" if total >= self.images_per_category else " "
            lines.append(
                f"    {status} {cat}: {total}/{self.images_per_category} "
                f"({kw_count} keywords)"
            )
        return "\n".join(lines)


# ------------------------------------------------------------------ #
#  Convenience functions                                               #
# ------------------------------------------------------------------ #

def create_id_collector(output_dir: str) -> IDCollector:
    return IDCollector(output_dir)


def scan_and_get_ids(output_dir: str) -> Set[str]:
    """Scan and return all downloaded IDs."""
    collector = IDCollector(output_dir)
    collector.scan_all()
    return collector.get_global_ids()
