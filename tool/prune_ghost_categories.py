"""
Ghost Category Cleaner
======================

Removes "ghost categories" from the saved crawler progress document.

A ghost category is a category that is still recorded in
``crawler_progress`` (categories / category_download_counts /
keyword_to_category) while its folder under OUTPUT_DIR has been deleted
or moved away. On every restart the on-disk count calibration resets its
total to 0, so it sits under-target forever:

  * its stale keywords carry the largest gap and are therefore scheduled
    first, wasting the hourly platform quota on 100% duplicate searches;
  * the per-category target is diluted by the extra category
    (TOTAL_IMAGES / category_count);
  * the iteration loop can never conclude that all targets are met.

The crawler prunes such categories automatically when resuming (see
``SmartImageCrawler._prune_ghost_categories``); this tool is the one-off
cleanup for a progress document that was already polluted, and it uses
the same detection rule: no images left on disk, the category still owns
downloaded IDs in the ledger, and it has no keywords of its own (which is
how folder-absorbed categories differ from documented requirements).
Pass ``--category`` to remove any other category from the task: folders
are never deleted, only task entries.

The downloaded-ID ledger (``category_downloaded_ids``) is never touched,
so the images of a removed category are not re-downloaded later.

As a class:
    from tool.prune_ghost_categories import GhostCategoryCleaner
    cleaner = GhostCategoryCleaner()
    cleaner.find()                 # what would be removed
    cleaner.clean(apply=False)     # dry-run
    cleaner.clean(apply=True)      # rewrite the progress document

As a command line tool:
    python tool/prune_ghost_categories.py scan
    python tool/prune_ghost_categories.py clean
    python tool/prune_ghost_categories.py clean --apply
    python tool/prune_ghost_categories.py clean --category old --apply
    python tool/prune_ghost_categories.py scan --dir D:/PIC

STOP the crawler before running "clean --apply": a running crawler saves
progress continuously and would write the ghost category back.
"""

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

# Allow running both as "python tool/prune_ghost_categories.py" and
# "-m tool.prune_ghost_categories"
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import CONFIG  # noqa: E402
from progress_manager import (  # noqa: E402
    find_ghost_categories,
    has_matching_dir,
    scan_category_dirs,
)
from storage import get_storage  # noqa: E402

logger = logging.getLogger(__name__)

PROGRESS_DOC = "crawler_progress"

# Image extensions recognised as crawler downloads
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def _as_id_list(value: Any) -> List[str]:
    """Normalise a ledger value: list, set or the legacy {"ids": [...]}"""
    if isinstance(value, dict):
        value = value.get("ids", [])
    if not value:
        return []
    return [str(pid) for pid in value]


class GhostCategoryCleaner:
    """Find and remove ghost categories inside the saved progress."""

    def __init__(self, output_dir: str = None):
        self.output_dir = Path(output_dir or CONFIG.output_dir)

    # ------------------------------------------------------------------ #
    #  Progress access                                                     #
    # ------------------------------------------------------------------ #

    def load_progress(self) -> Dict[str, Any]:
        """Load the crawler progress document from the storage backend."""
        data = get_storage().load_document(PROGRESS_DOC, {}) or {}
        if not isinstance(data, dict):
            raise ValueError(
                f"Progress document '{PROGRESS_DOC}' is not an object; "
                "cannot inspect categories"
            )
        return data

    # ------------------------------------------------------------------ #
    #  Disk state                                                          #
    # ------------------------------------------------------------------ #

    def has_images_on_disk(self, category: str) -> bool:
        """True when the category folder still holds downloaded images."""
        folder = self.output_dir / str(category)
        if not folder.is_dir():
            return False
        for path in folder.rglob("*"):
            if (path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
                    and not path.name.endswith(".tmp")):
                return True
        return False

    # ------------------------------------------------------------------ #
    #  Detection                                                           #
    # ------------------------------------------------------------------ #

    def find(self, progress: Dict[str, Any] = None,
             force_names: List[str] = None) -> List[Dict[str, Any]]:
        """Describe every ghost category of the given progress document.

        Args:
            progress: pre-loaded progress document (loaded when omitted).
            force_names: categories to remove even when the rule above does
                not match them.

        Returns:
            List of {"name", "folder_present", "images_on_disk",
            "persisted_total", "ledger_ids", "keywords"}.
        """
        data = self.load_progress() if progress is None else progress
        categories = data.get("categories", {}) or {}
        counts = data.get("category_download_counts", {}) or {}
        ledger = data.get("category_downloaded_ids", {}) or {}
        keyword_map = data.get("keyword_to_category", {}) or {}

        names = list(dict.fromkeys(list(categories) + list(counts)))
        disk_counts = {
            name: int(self.has_images_on_disk(name)) for name in names
        }
        ghosts = find_ghost_categories(
            categories, disk_counts, ledger,
            extra_names=[n for n in names if n not in categories],
        )
        for category in force_names or []:
            if category in ghosts:
                continue
            if category in names:
                ghosts.append(category)
            else:
                logger.warning("Category not in the saved progress: %s",
                               category)

        entries: List[Dict[str, Any]] = []
        for category in ghosts:
            category_keywords = {
                str(kw)
                for kw in (counts.get(category, {}) or {}).get("keywords", {})
            } | {
                kw for kw, cat in keyword_map.items() if cat == category
            }
            folder = self.output_dir / str(category)
            entries.append({
                "name": category,
                "folder_present": folder.is_dir(),
                "images_on_disk": disk_counts.get(category, 0),
                "own_keywords": len(categories.get(category) or []),
                "persisted_total": (
                    (counts.get(category, {}) or {}).get("total", 0)
                ),
                "ledger_ids": len(_as_id_list(ledger.get(category))),
                "keywords": sorted(category_keywords),
            })
        return entries

    def orphan_folders(self, progress: Dict[str, Any] = None) -> List[str]:
        """Folders under the output dir that belong to no task category."""
        data = self.load_progress() if progress is None else progress
        categories = data.get("categories", {}) or {}
        counts = data.get("category_download_counts", {}) or {}
        names = list(dict.fromkeys(list(categories) + list(counts)))
        return [
            dir_name for lower, dir_name in
            sorted(scan_category_dirs(str(self.output_dir)).items())
            if not any(has_matching_dir(cat, {lower: dir_name})
                       for cat in names)
        ]

    def report(self) -> Dict[str, Any]:
        """Summary of the current ghost-category state (read-only)."""
        data = self.load_progress()
        categories = data.get("categories", {}) or {}
        counts = data.get("category_download_counts", {}) or {}
        return {
            "output_dir": str(self.output_dir),
            "folders_on_disk": sorted(scan_category_dirs(
                str(self.output_dir)
            ).values()),
            "progress_categories": sorted(categories),
            "counted_categories": sorted(counts),
            "iteration": data.get("current_iteration", 0),
            "ghosts": self.find(data),
            "orphan_folders": self.orphan_folders(data),
        }

    # ------------------------------------------------------------------ #
    #  Cleanup                                                             #
    # ------------------------------------------------------------------ #

    @staticmethod
    def strip(progress: Dict[str, Any], ghosts: List[Dict[str, Any]]
              ) -> Dict[str, Any]:
        """Remove ghost categories from a progress document (in place).

        Keeps ``category_downloaded_ids`` untouched: it is the dedup
        ledger, not a task list. The keywords of a ghost category are
        unscheduled everywhere they appear (mapping, usage list, current
        list, duplicate statistics).
        """
        ghost_names = [entry["name"] for entry in ghosts]
        ghost_keywords: set = set()
        for entry in ghosts:
            ghost_keywords.update(kw.lower() for kw in entry["keywords"])

        categories = progress.get("categories", {}) or {}
        counts = progress.get("category_download_counts", {}) or {}
        keyword_map = progress.get("keyword_to_category", {}) or {}
        dup_rates = progress.get("keyword_duplicate_rates", {}) or {}
        overrides = progress.get("target_overrides", {}) or {}

        for category in ghost_names:
            categories.pop(category, None)
            counts.pop(category, None)
            overrides.pop(category, None)
            for kw in [k for k, v in keyword_map.items() if v == category]:
                del keyword_map[kw]

        for key in ("paused_categories", "paused_review_categories"):
            value = progress.get(key)
            if isinstance(value, list):
                progress[key] = [c for c in value if c not in ghost_names]

        for key in ("used_keywords", "current_keywords"):
            value = progress.get(key)
            if isinstance(value, list):
                progress[key] = [
                    kw for kw in value
                    if str(kw).lower() not in ghost_keywords
                ]

        for kw in [k for k in dup_rates
                   if str(k).lower() in ghost_keywords]:
            del dup_rates[kw]

        progress["categories"] = categories
        progress["category_download_counts"] = counts
        progress["keyword_to_category"] = keyword_map
        progress["keyword_duplicate_rates"] = dup_rates
        progress["target_overrides"] = overrides
        return progress

    def _backup(self, progress: Dict[str, Any]) -> Path:
        """Write the untouched progress document next to the image store."""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = self.output_dir / f".crawler_progress_backup_{stamp}.json"
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(progress, f, ensure_ascii=False, indent=2)
        return backup_path

    def clean(self, apply: bool = False,
              force_names: List[str] = None) -> Dict[str, Any]:
        """Remove ghost categories (dry-run unless apply=True)."""
        data = self.load_progress()
        ghosts = self.find(data, force_names)
        summary = {
            "apply": apply,
            "removed_categories": [entry["name"] for entry in ghosts],
            "folder_still_present": [
                entry["name"] for entry in ghosts if entry["folder_present"]
            ],
            "removed_keywords": sorted(
                {kw for entry in ghosts for kw in entry["keywords"]}
            ),
            "backup": None,
        }
        if not ghosts:
            logger.info("No ghost category found; progress untouched.")
            return summary
        if apply:
            summary["backup"] = str(self._backup(data))
            self.strip(data, ghosts)
            get_storage().save_document(PROGRESS_DOC, data)
            logger.info(
                "Removed %d ghost categor(ies) from %s (backup: %s)",
                len(ghosts), PROGRESS_DOC, summary["backup"],
            )
        return summary


# ------------------------------------------------------------------ #
#  CLI                                                                 #
# ------------------------------------------------------------------ #

def _print_report(cleaner: GhostCategoryCleaner) -> None:
    rep = cleaner.report()
    print(f"Image dir            : {rep['output_dir']}")
    print(f"Folders on disk      : {', '.join(rep['folders_on_disk']) or '-'}")
    print(f"Progress categories  : {', '.join(rep['progress_categories']) or '-'}")
    print(f"Counted categories   : {', '.join(rep['counted_categories']) or '-'}")
    print(f"Saved iteration      : {rep['iteration']}")
    ghosts = rep["ghosts"]
    print(f"Ghost categories     : {len(ghosts)}")
    for entry in ghosts:
        folder_note = ("empty folder left" if entry["folder_present"]
                       else "folder deleted")
        print(f"  - {entry['name']}: {folder_note}, "
              f"{entry['ledger_ids']} downloaded ID(s), "
              f"{len(entry['keywords'])} keyword(s)")
        for kw in entry["keywords"]:
            print(f"      * {kw}")
    orphans = rep["orphan_folders"]
    print(f"Leftover folders     : {len(orphans)}"
          f"{'' if not orphans else ': ' + ', '.join(orphans)}")
    if orphans:
        print("  (ignored by the crawler: folders are not turned into "
              "categories any more)")


def _print_clean(cleaner: GhostCategoryCleaner, apply: bool,
                 force_names: List[str]) -> None:
    summary = cleaner.clean(apply=apply, force_names=force_names)
    mode = "APPLIED" if apply else "DRY-RUN (nothing written, use --apply)"
    print(f"[{mode}]")
    if not summary["removed_categories"]:
        print("  no ghost category found")
        return
    print(f"  categories to remove: {', '.join(summary['removed_categories'])}")
    print(f"  keywords to unschedule: {len(summary['removed_keywords'])}")
    for kw in summary["removed_keywords"]:
        print(f"      - {kw}")
    for name in summary["folder_still_present"]:
        print(f"  NOTE: the folder of '{name}' is left on disk; delete it "
              f"yourself if you do not want to keep those images")
    if summary["backup"]:
        print(f"  progress backup     : {summary['backup']}")
    print("  category_downloaded_ids (dedup ledger) is kept untouched")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Remove ghost categories (category without folder) "
                    "from the saved crawler progress."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_dir_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--dir", default=None,
            help="Image directory (default: OUTPUT_DIR from config.env)",
        )

    p_scan = sub.add_parser("scan", help="Show ghost categories (read-only)")
    _add_dir_option(p_scan)

    p_clean = sub.add_parser(
        "clean",
        help="Remove ghost categories from the progress document "
             "(dry-run unless --apply); stop the crawler first",
    )
    _add_dir_option(p_clean)
    p_clean.add_argument(
        "--category", action="append", default=[], metavar="NAME",
        help="remove this category even though its folder still exists "
             "(repeatable)",
    )
    p_clean.add_argument(
        "--apply", action="store_true",
        help="Actually rewrite the progress document (default: dry-run)",
    )

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
    )
    cleaner = GhostCategoryCleaner(args.dir)
    try:
        if args.command == "scan":
            _print_report(cleaner)
        elif args.command == "clean":
            if args.apply:
                print("WARNING: make sure the crawler is stopped, otherwise "
                      "its next progress save writes the ghost back.")
            _print_clean(cleaner, args.apply, args.category)
        return 0
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
