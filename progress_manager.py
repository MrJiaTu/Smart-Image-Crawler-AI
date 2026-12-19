"""
Progress Manager
=================

Handles persistence and restoration of crawling task state.
"""

import math
import logging
from typing import Dict, List, Set, Any
from pathlib import Path
from datetime import datetime

from config import CONFIG
from storage import get_storage

logger = logging.getLogger(__name__)


class ProgressManager:
    """Manages crawling progress persistence and restoration."""

    def __init__(self, output_dir: str = None):
        self.output_dir = Path(output_dir or CONFIG.output_dir)

        # State fields
        self.current_iteration: int = 0
        self.keyword_mapping: Dict[str, List[str]] = {}
        self.keyword_to_category: Dict[str, str] = {}
        self.categories: Dict[str, List[str]] = {}
        self.category_download_counts: Dict[str, Dict] = {}
        self.used_keywords: List[str] = []
        self.keyword_duplicate_rates: Dict[str, Dict] = {}
        self.global_downloaded_ids: Set[str] = set()
        self.category_downloaded_ids: Dict[str, Set[str]] = {}
        self.effectiveness_history: List[Dict] = []
        self._current_keywords: List[str] = []
        self._is_resumed: bool = False
        # Currently effective requirement review criteria (persisted with
        # progress and restored on restart)
        self.requirement_criteria: str = ""

        # Fingerprint of the requirement docs at the time this progress was
        # created; used to detect a new/changed requirement document and
        # force a clean re-parse instead of resuming stale task state
        self.requirement_fingerprint: str = ""

        # Per-category download targets set at runtime via live console;
        # falls back to the global effective target when absent.
        self.target_overrides: Dict[str, int] = {}
        self.document_targets: Dict[str, int] = {}
        self.total_override: int | None = None
        self.pending_samples: Dict[str, tuple[str, str]] = {}
        # The last in-flight score can finish after stop but before feedback.
        self.feedback_pending = False

        # Categories whose downloads are temporarily paused via the
        # live console; persisted with progress so restarts keep them paused.
        self.paused_categories: Set[str] = set()

        # Categories whose quality review is temporarily paused via the
        # live console; images of these categories are skipped by both
        # sampling and full reviews until resumed. Persisted with progress.
        self.paused_review_categories: Set[str] = set()

    # ------------------------------------------------------------------ #
    #  Persistence                                                         #
    # ------------------------------------------------------------------ #

    def save_progress(self, additional_data: Dict = None) -> None:
        """Save current progress to disk."""
        if len(self.used_keywords) > CONFIG.max_used_keywords:
            self.used_keywords = self.used_keywords[-CONFIG.max_used_keywords:]

        progress_data: Dict[str, Any] = {
            "current_iteration": self.current_iteration,
            "keyword_mapping": self.keyword_mapping,
            "effectiveness_history": self.effectiveness_history,
            "current_keywords": self._current_keywords,
            "categories": self.categories,
            "keyword_to_category": self.keyword_to_category,
            "category_download_counts": self.category_download_counts,
            "used_keywords": self.used_keywords,
            "keyword_duplicate_rates": self.keyword_duplicate_rates,
            "target_overrides": self.target_overrides,
            "document_targets": self.document_targets,
            "total_override": self.total_override,
            "pending_samples": self.pending_samples,
            "feedback_pending": self.feedback_pending,
            "paused_categories": sorted(self.paused_categories),
            "paused_review_categories": sorted(self.paused_review_categories),
            "requirement_criteria": self.requirement_criteria,
            "requirement_fingerprint": self.requirement_fingerprint,
            "category_downloaded_ids": {
                k: list(v) for k, v in self.category_downloaded_ids.items()
            },
            "timestamp": datetime.now().isoformat(),
        }

        if additional_data:
            progress_data.update(additional_data)

        get_storage().save_document("crawler_progress", progress_data)
        logger.debug("Progress saved.")

    def load_progress(self) -> bool:
        """Load progress from the storage backend. Returns True on success."""
        try:
            data = get_storage().load_document("crawler_progress")
            if data is None:
                return False

            self.current_iteration = data.get("current_iteration", 0)
            self.keyword_mapping = data.get("keyword_mapping", {})
            self.effectiveness_history = data.get("effectiveness_history", [])
            self._current_keywords = data.get("current_keywords", [])
            self.categories = data.get("categories", {})
            self.keyword_to_category = data.get("keyword_to_category", {})
            self.category_download_counts = data.get("category_download_counts", {})
            self.used_keywords = data.get("used_keywords", [])
            # The keyword_status field from old progress files is no longer
            # loaded: keyword quality is now tracked solely by the knowledge
            # base (keywords.json)
            self.keyword_duplicate_rates = data.get("keyword_duplicate_rates", {})
            self.target_overrides = data.get("target_overrides", {})
            self.document_targets = data.get("document_targets", {})
            pending = data.get("pending_samples", {})
            self.pending_samples = {}
            if isinstance(pending, dict):
                for name, entry in pending.items():
                    if (isinstance(entry, (tuple, list)) and len(entry) == 2
                            and all(isinstance(part, str) for part in entry)):
                        self.pending_samples[name] = tuple(entry)
            self.feedback_pending = data.get("feedback_pending", False)
            if self.total_override is None:
                self.total_override = data.get("total_override")
            self.paused_categories = set(data.get("paused_categories", []))
            self.paused_review_categories = set(
                data.get("paused_review_categories", [])
            )
            self.requirement_criteria = str(
                data.get("requirement_criteria", "") or ""
            )
            self.requirement_fingerprint = str(
                data.get("requirement_fingerprint", "") or ""
            )

            raw_category_ids = data.get("category_downloaded_ids", {})
            self.category_downloaded_ids = {
                k: set(map(str, v.get("ids", []) if isinstance(v, dict) else v))
                for k, v in raw_category_ids.items()
            }

            # Backward compatibility: old format used plain int counts
            for cat, val in self.category_download_counts.items():
                if isinstance(val, (int, float)):
                    self.category_download_counts[cat] = {
                        "total": val, "keywords": {},
                    }

            self._is_resumed = True
            logger.info("Progress loaded, iteration: %d", self.current_iteration)
            return True

        except Exception as e:
            logger.error("Failed to load progress: %s", e)
            return False

    # ------------------------------------------------------------------ #
    #  State updates                                                       #
    # ------------------------------------------------------------------ #

    def update_from_id_collector(self, id_collector) -> None:
        """Sync state from an IDCollector instance."""
        self.global_downloaded_ids = id_collector.get_global_ids()
        self.category_downloaded_ids = id_collector.get_all_category_ids()

        for category in self.categories:
            if category not in self.category_download_counts:
                self.category_download_counts[category] = {
                    "total": 0, "keywords": {},
                }
            actual = id_collector.get_category_image_count(category)
            self.category_download_counts[category]["total"] = actual

    def update_category_count(
        self, category: str, keyword: str, count: int,
    ) -> None:
        """Increment the download count for a category/keyword."""
        if not category:
            return
        if category not in self.category_download_counts:
            self.category_download_counts[category] = {
                "total": 0, "keywords": {},
            }
        self.category_download_counts[category]["total"] += count
        if keyword:
            kws = self.category_download_counts[category].get("keywords", {})
            kws[keyword] = kws.get(keyword, 0) + count
            self.category_download_counts[category]["keywords"] = kws

    # ------------------------------------------------------------------ #
    #  Query helpers                                                       #
    # ------------------------------------------------------------------ #

    @property
    def total_limit(self) -> int | None:
        """Only an explicit total is a hard cap. Config targets are minima."""
        return self.total_override or self.document_targets.get("total_images")

    @property
    def total_target(self) -> int:
        if self.total_limit is not None:
            return self.total_limit
        return sum(self._target_of(cat) for cat in self.category_download_counts)

    def get_effective_category_target(self) -> int:
        n = max(1, len(self.category_download_counts) or len(self.categories))
        if self.total_limit is not None:
            return math.ceil(self.total_limit / n)
        return self.document_targets.get(
            "per_category", max(CONFIG.images_per_category, math.ceil(CONFIG.total_images / n))
        )

    def _target_of(self, category: str) -> int:
        if category in self.target_overrides:
            return self.target_overrides[category]
        if self.total_limit is None:
            return self.get_effective_category_target()

        # Reserve live overrides first. Assign remainder slots in document
        # order, so the last category never causes a rounded-up overshoot.
        categories = self.category_download_counts or self.categories
        free = [cat for cat in categories if cat not in self.target_overrides]
        if category not in free:
            return 0
        reserved = sum(self.target_overrides.get(cat, 0) for cat in categories)
        share, extra = divmod(max(0, self.total_limit - reserved), len(free))
        return share + int(free.index(category) < extra)

    @property
    def active_count(self) -> int:
        return sum(data["total"] for data in self.category_download_counts.values())

    def remaining_for(self, category: str) -> int:
        have = self.category_download_counts.get(category, {}).get("total", 0)
        gap = self._target_of(category) - have
        if self.total_limit is not None:
            gap = min(gap, self.total_limit - self.active_count)
        return max(0, gap)

    def get_category_progress(self) -> str:
        """Return a formatted string showing per-category progress."""
        lines: List[str] = []
        for cat, data in self.category_download_counts.items():
            total = data.get("total", 0)
            target = self._target_of(cat)
            status = "✓" if total >= target else " "
            if cat in self.paused_categories:
                status = "⏸"
            kw_count = len(data.get("keywords", {}))
            paused_note = "  [已暂停下载]" if cat in self.paused_categories else ""
            if cat in self.paused_review_categories:
                paused_note += "  [已暂停审核]"
            lines.append(
                f"    {status} {cat}: {total}/{target} ({kw_count} keywords)"
                f"{paused_note}"
            )
        return "\n".join(lines)

    def get_under_target_categories(self) -> List[tuple]:
        """
        Return categories below their target.

        Returns:
            List of (category, gap, existing_keyword_list).
        """
        result: List[tuple] = []
        for cat, data in self.category_download_counts.items():
            gap = self.remaining_for(cat)
            if gap > 0:
                existing_kws = list(data.get("keywords", {}).keys())
                result.append((cat, gap, existing_kws))
        result.sort(key=lambda x: x[1], reverse=True)
        return result

    def should_continue_by_category(self) -> tuple:
        """Check whether iteration should continue based on category targets.

        Paused categories are excluded from target evaluation: they neither
        block stopping (when all active categories met their targets) nor
        keep the loop spinning when only paused categories remain under-target.
        """
        under_target = [cat for cat in self.category_download_counts
                        if cat not in self.paused_categories and self.remaining_for(cat)]
        if under_target:
            return True, f"Under-target categories: {', '.join(under_target)}"
        if self.paused_categories:
            return False, "No work remaining in active categories"
        if self.total_limit and self.active_count < self.total_limit:
            return False, "Explicit category targets leave no room for the remaining total"
        return False, "All targets met"

    def get_priority_keywords(self, keywords: List[str]) -> List[str]:
        """Sort keywords by category gap (largest gap first)."""
        category_gaps: Dict[str, int] = {}
        for cat, data in self.category_download_counts.items():
            gap = self._target_of(cat) - data.get("total", 0)
            if gap > 0:
                category_gaps[cat] = gap

        if not category_gaps:
            return keywords

        sorted_cats = sorted(
            category_gaps.items(), key=lambda x: x[1], reverse=True,
        )

        cat_keywords: Dict[str, List[str]] = {}
        uncategorized: List[str] = []

        for kw in keywords:
            cat = self.keyword_to_category.get(kw.lower())
            if cat and cat != "uncategorized":
                cat_keywords.setdefault(cat, []).append(kw)
            else:
                uncategorized.append(kw)

        priority: List[str] = []
        for cat, _ in sorted_cats:
            if cat in cat_keywords:
                priority.extend(cat_keywords[cat])

        for cat, kws in cat_keywords.items():
            if cat not in [c for c, _ in sorted_cats]:
                priority.extend(kws)

        priority.extend(uncategorized)
        return priority


# ------------------------------------------------------------------ #
#  Ghost-category helpers                                              #
# ------------------------------------------------------------------ #

def scan_category_dirs(output_dir: str = None) -> Dict[str, str]:
    """Map lowercased top-level category dir names to their real names."""
    base = Path(output_dir or CONFIG.output_dir)
    dirs: Dict[str, str] = {}
    if not base.exists():
        return dirs
    for entry in base.iterdir():
        if entry.is_dir() and not entry.name.startswith("."):
            dirs[entry.name.lower()] = entry.name
    return dirs


def has_matching_dir(
    category: str, existing_dirs: Dict[str, str],
) -> bool:
    """True when a top-level directory could belong to this category.

    Uses the same loose rules as the category reconciliation (exact
    case-insensitive name, then substring in either direction) so a
    category whose folder is only named slightly differently is never
    mistaken for a ghost.
    """
    cat_lower = str(category).lower()
    if cat_lower in existing_dirs:
        return True
    return any(cat_lower in d or d in cat_lower for d in existing_dirs)


def find_ghost_categories(
    categories: Dict[str, Any],
    disk_counts: Dict[str, int],
    ledger_ids: Dict[str, Any],
    extra_names: List[str] = None,
) -> List[str]:
    """Categories left over from an earlier task that can never be filled.

    A category is a ghost when all of these hold:
      1. no images of it are left on disk (its folder was deleted, or only
         an empty folder created by the bug itself remains);
      2. it owns downloaded IDs in the ledger, so it really was collected
         before (its images were removed on purpose);
      3. it has no keywords of its own, i.e. it was never part of the
         requirement document -- categories absorbed from leftover folders
         are stored with an empty keyword list.

    Such a category sits under-target forever: the on-disk calibration
    resets it to 0 on every restart, its stale keywords carry the largest
    gap and are therefore scheduled first (burning platform quota on 100%
    duplicate searches), the per-category target gets diluted by the extra
    category, and the loop never concludes that all targets are met.

    Condition 3 is what protects a live requirement: deleting the folder of
    a documented category means "collect it again", so it keeps its
    keywords and is never pruned here.

    Args:
        categories: category name -> its own (document) keyword list.
        disk_counts: category name -> number of image files on disk.
        ledger_ids: category_downloaded_ids (sets, lists or the legacy
            {"ids": [...]} wrapper).
        extra_names: categories known only to the download counts.

    Returns:
        Names of the ghost categories, in the given order.
    """
    names = list(dict.fromkeys(
        list(categories) + list(extra_names or [])
    ))
    ghosts: List[str] = []
    for category in names:
        if disk_counts.get(category):
            continue
        if categories.get(category):
            continue
        ids = ledger_ids.get(category)
        if isinstance(ids, dict):
            # Legacy {"ids": [...]} wrapper
            ids = ids.get("ids", [])
        if ids:
            ghosts.append(category)
    return ghosts


# ------------------------------------------------------------------ #
#  Convenience function                                                #
# ------------------------------------------------------------------ #

def create_progress_manager(output_dir: str = None) -> ProgressManager:
    return ProgressManager(output_dir)
