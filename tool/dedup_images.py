"""
Local Duplicate Image Remover
=============================

Removes locally duplicated images by photo ID, guided by the crawler
database (storage backend: json or sqlite).

Images are stored as ``OUTPUT_DIR/<category or keyword>/<photo_id>.jpg``;
the same photo can land in several folders when keywords overlap. This
tool groups local files by photo ID (filename stem) and, for every ID
with more than one copy, keeps a single authoritative copy and removes
the rest.

Which copy is kept (in priority order):
  1. A copy whose folder is recorded in the database as owning that ID
     (crawler_progress.category_downloaded_ids, keyword folders resolved
     via keyword_to_category);
  2. Otherwise the largest file on disk (ties broken by newest mtime),
     so the highest-quality copy survives.

As a class:
    from tool.dedup_images import DuplicateImageRemover
    remover = DuplicateImageRemover()
    remover.report()                  # dry-run summary
    remover.clean(apply=False)        # dry-run, list what would be removed
    remover.clean(apply=True)         # actually delete the duplicates

As a command line tool:
    python tool/dedup_images.py scan                 # dry-run statistics
    python tool/dedup_images.py clean                # dry-run removal plan
    python tool/dedup_images.py clean --apply        # really delete
    python tool/dedup_images.py scan --dir D:/imgs   # custom image dir
    # NOTE: --dir belongs to the subcommand, put it AFTER scan/clean
"""

import argparse
import logging
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set

# Allow running both as "python tool/dedup_images.py" and "-m tool.dedup_images"
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import CONFIG  # noqa: E402
from storage import get_storage  # noqa: E402

logger = logging.getLogger(__name__)

# Image extensions recognised as crawler downloads
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


class DuplicateImageRemover:
    """Deduplicate local image files by photo ID using database records."""

    def __init__(self, output_dir: str = None):
        self.output_dir = Path(output_dir or CONFIG.output_dir)
        # photo_id -> set of category names that own it (from the database)
        self._photo_categories: Dict[str, Set[str]] = {}
        # lowercase keyword -> category name
        self._keyword_to_category: Dict[str, str] = {}
        # every ID known to the database (platform history + categories)
        self._known_ids: Set[str] = set()
        self._db_loaded = False

    # ------------------------------------------------------------------ #
    #  Database mappings                                                  #
    # ------------------------------------------------------------------ #

    def _load_db_mappings(self) -> None:
        """Load ID ownership mappings from the storage backend (once)."""
        if self._db_loaded:
            return
        storage = get_storage()

        # Category -> photo IDs (works for both json and sqlite backends;
        # the sqlite backend reassembles the split document transparently)
        progress = storage.load_document("crawler_progress", {}) or {}
        if not isinstance(progress, dict):
            progress = {}
        category_ids_raw = progress.get("category_downloaded_ids", {}) or {}

        photo_categories: Dict[str, Set[str]] = defaultdict(set)
        for category, ids in category_ids_raw.items():
            # Tolerate the legacy {"ids": [...]} wrapper
            if isinstance(ids, dict):
                ids = ids.get("ids", [])
            for pid in ids:
                photo_categories[str(pid)].add(str(category))
        self._photo_categories = dict(photo_categories)

        self._keyword_to_category = {
            str(kw).lower(): str(cat)
            for kw, cat in (progress.get("keyword_to_category", {}) or {}).items()
        }

        # Full ID history: per-platform downloaded IDs + category IDs
        known: Set[str] = set()
        for ids in storage.load_all_platform_ids().values():
            known.update(str(pid) for pid in ids)
        known.update(photo_categories.keys())
        self._known_ids = known
        self._db_loaded = True
        logger.info(
            "Database mappings loaded: %d known ID(s), %d ID(s) with "
            "category ownership", len(known), len(photo_categories),
        )

    def _folder_owns(self, photo_id: str, folder_name: str) -> bool:
        """True when the database records the folder as owner of the ID.

        The folder may be a category directory itself or a keyword
        directory that maps to an owning category.
        """
        categories = self._photo_categories.get(photo_id)
        if not categories:
            return False
        if folder_name in categories:
            return True
        return self._keyword_to_category.get(folder_name.lower()) in categories

    # ------------------------------------------------------------------ #
    #  Local scan                                                         #
    # ------------------------------------------------------------------ #

    def scan_local_images(self) -> Dict[str, List[Path]]:
        """Group all local image files by photo ID (filename stem).

        Hidden directories (.evaluations, .references, ...) and .tmp
        files are skipped.
        """
        groups: Dict[str, List[Path]] = defaultdict(list)
        if not self.output_dir.exists():
            logger.warning("Output dir does not exist: %s", self.output_dir)
            return groups

        # Resolve the storage database path (sqlite backend only) so it is
        # never treated as an image even when it lives inside the dir
        storage = get_storage()
        db_path_fn = getattr(storage, "db_path", None)
        db_resolved = db_path_fn().resolve() if callable(db_path_fn) else None

        for fp in self.output_dir.rglob("*"):
            if not fp.is_file() or fp.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            if fp.name.endswith(".tmp"):
                continue
            # Never touch the storage database even if it lives in the dir
            if db_resolved is not None and fp.resolve() == db_resolved:
                continue
            # Skip hidden helper directories anywhere in the path
            if any(part.startswith(".") for part in fp.relative_to(self.output_dir).parts):
                continue
            groups[fp.stem].append(fp)
        return groups

    def find_duplicates(self) -> Dict[str, List[Path]]:
        """Photo IDs that exist on disk more than once."""
        return {
            photo_id: sorted(paths)
            for photo_id, paths in self.scan_local_images().items()
            if len(paths) > 1
        }

    # ------------------------------------------------------------------ #
    #  Deduplication plan                                                 #
    # ------------------------------------------------------------------ #

    def choose_keeper(self, photo_id: str, paths: List[Path]) -> Path:
        """Pick the single copy to keep for a duplicated photo ID."""
        owned = [p for p in paths if self._folder_owns(photo_id, p.parent.name)]
        candidates = owned or paths
        # Largest file wins (best quality); newest mtime breaks ties
        return max(
            candidates,
            key=lambda p: (p.stat().st_size, p.stat().st_mtime),
        )

    def plan(self) -> List[Dict]:
        """Build the removal plan: for each duplicated ID keep one copy.

        Returns:
            List of {"photo_id", "in_database", "keep", "remove"} entries.
        """
        self._load_db_mappings()
        entries: List[Dict] = []
        for photo_id, paths in self.find_duplicates().items():
            keeper = self.choose_keeper(photo_id, paths)
            entries.append({
                "photo_id": photo_id,
                "in_database": photo_id in self._known_ids,
                "keep": keeper,
                "remove": [p for p in paths if p != keeper],
            })
        entries.sort(key=lambda e: e["photo_id"])
        return entries

    def report(self) -> Dict:
        """Dry-run statistics about local duplication state."""
        self._load_db_mappings()
        groups = self.scan_local_images()
        duplicates = {pid: ps for pid, ps in groups.items() if len(ps) > 1}
        plan = self.plan()
        removable = [p for e in plan for p in e["remove"]]
        return {
            "output_dir": str(self.output_dir),
            "known_ids_in_database": len(self._known_ids),
            "total_image_files": sum(len(ps) for ps in groups.values()),
            "unique_photo_ids": len(groups),
            "duplicated_photo_ids": len(duplicates),
            "removable_copies": len(removable),
            "removable_bytes": sum(p.stat().st_size for p in removable),
            "unknown_ids": sorted(
                pid for pid in groups if pid not in self._known_ids
            ),
        }

    # ------------------------------------------------------------------ #
    #  Cleanup                                                            #
    # ------------------------------------------------------------------ #

    def clean(self, apply: bool = False) -> Dict:
        """Remove duplicated copies (dry-run unless apply=True).

        Returns:
            Summary dict with removed count / freed bytes and per-file list.
        """
        plan = self.plan()
        removed_files: List[str] = []
        freed_bytes = 0
        for entry in plan:
            for path in entry["remove"]:
                size = path.stat().st_size
                if apply:
                    try:
                        path.unlink()
                    except OSError as e:
                        logger.warning("Failed to remove %s: %s", path, e)
                        continue
                removed_files.append(str(path))
                freed_bytes += size
        summary = {
            "apply": apply,
            "duplicated_photo_ids": len(plan),
            "removed_copies": len(removed_files),
            "freed_bytes": freed_bytes,
            "removed_files": removed_files,
        }
        if apply:
            logger.info(
                "Removed %d duplicate cop(ies), freed %.2f MB",
                summary["removed_copies"], freed_bytes / 1024 / 1024,
            )
        return summary


# ------------------------------------------------------------------ #
#  CLI                                                                 #
# ------------------------------------------------------------------ #

def _print_report(remover: DuplicateImageRemover) -> None:
    rep = remover.report()
    print(f"Image dir            : {rep['output_dir']}")
    print(f"Database known IDs   : {rep['known_ids_in_database']}")
    print(f"Total image files    : {rep['total_image_files']}")
    print(f"Unique photo IDs     : {rep['unique_photo_ids']}")
    print(f"Duplicated photo IDs : {rep['duplicated_photo_ids']}")
    print(f"Removable copies     : {rep['removable_copies']} "
          f"({rep['removable_bytes'] / 1024 / 1024:.2f} MB)")
    unknown = rep["unknown_ids"]
    if unknown:
        preview = ", ".join(unknown[:10])
        more = f" ... (+{len(unknown) - 10} more)" if len(unknown) > 10 else ""
        print(f"IDs not in database  : {len(unknown)} ({preview}{more})")


def _print_clean(remover: DuplicateImageRemover, apply: bool,
                 limit: Optional[int]) -> None:
    summary = remover.clean(apply=apply)
    mode = "APPLIED" if apply else "DRY-RUN (nothing deleted, use --apply)"
    print(f"[{mode}] duplicated IDs: {summary['duplicated_photo_ids']}, "
          f"copies {'removed' if apply else 'to remove'}: "
          f"{summary['removed_copies']}, "
          f"space {'freed' if apply else 'reclaimable'}: "
          f"{summary['freed_bytes'] / 1024 / 1024:.2f} MB")
    files = summary["removed_files"]
    if limit is not None:
        files = files[:limit]
    for fp in files:
        print(f"  - {fp}")
    if limit is not None and len(summary["removed_files"]) > limit:
        print(f"  ... (+{len(summary['removed_files']) - limit} more)")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deduplicate local images by photo ID using the "
                    "crawler database records."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_dir_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--dir", default=None,
            help="Image directory (default: OUTPUT_DIR from config.env)",
        )

    p_scan = sub.add_parser(
        "scan", help="Show duplication statistics (read-only)",
    )
    _add_dir_option(p_scan)

    p_clean = sub.add_parser(
        "clean", help="Remove duplicated copies (dry-run unless --apply)",
    )
    _add_dir_option(p_clean)
    p_clean.add_argument(
        "--apply", action="store_true",
        help="Actually delete files (default: dry-run)",
    )
    p_clean.add_argument(
        "--limit", type=int, default=50,
        help="Max removed-file lines to print (default: 50)",
    )

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
    )
    remover = DuplicateImageRemover(args.dir)
    try:
        if args.command == "scan":
            _print_report(remover)
        elif args.command == "clean":
            _print_clean(remover, args.apply, args.limit)
        return 0
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
