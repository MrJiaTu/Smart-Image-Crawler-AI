"""
Pexels Progress Merger
======================

One-off utility to merge the three historical Pexels progress files:

    pexels_progress.json      (legacy, no dot prefix)
    .pexels_progress.json     (active file used by storage.py)
    .pexels_backup.json       (read-only backup snapshot)

All ``downloaded_ids`` are unioned and deduplicated; per-category ID maps
are merged the same way. Metadata (query / page / last_update / ...) is
taken from the most recently updated file that carries it.

Usage:
    python merge_pexels_progress.py [DIR] [--output FILE] [--dry-run]

DIR defaults to the directory containing this script (project root).
"""

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

SOURCE_FILES = (
    ".pexels_progress.json",   # active file first: its metadata wins on ties
    "pexels_progress.json",
    ".pexels_backup.json",
)

META_KEYS = ("query", "page", "last_update", "timestamp")


def load_json(file_path: Path):
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError) as e:
        print(f"  [WARN] cannot read {file_path.name}: {e}")
        return None


def extract_ids(data):
    """Return downloaded_ids from either file format."""
    if isinstance(data, dict):
        ids = data.get("downloaded_ids", [])
    elif isinstance(data, list):
        ids = data
    else:
        ids = []
    return {str(v).strip() for v in ids if str(v).strip()}


def extract_categories(data):
    """Return {category: set(ids)} from backup-style files."""
    categories = {}
    if isinstance(data, dict):
        for cat, ids in (data.get("categories") or {}).items():
            if isinstance(ids, list):
                categories[cat] = {str(v) for v in ids}
    return categories


def parse_timestamp(data):
    if not isinstance(data, dict):
        return None
    for key in ("last_update", "timestamp"):
        value = data.get(key)
        if not value:
            continue
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            continue
    return None


def atomic_write_json(file_path: Path, data) -> None:
    tmp_path = file_path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    shutil.move(str(tmp_path), str(file_path))


def merge(directory: Path, output_name: str, dry_run: bool) -> int:
    merged_ids = set()
    merged_categories = {}
    metadata = {}
    meta_time = None
    per_file_stats = []

    for name in SOURCE_FILES:
        file_path = directory / name
        data = load_json(file_path)
        if data is None:
            per_file_stats.append((name, 0, "missing/unreadable"))
            continue

        ids = extract_ids(data)
        new_ids = ids - merged_ids
        merged_ids |= ids

        for cat, cat_ids in extract_categories(data).items():
            merged_categories.setdefault(cat, set()).update(cat_ids)

        ts = parse_timestamp(data)
        if ts is not None and (meta_time is None or ts >= meta_time):
            meta_time = ts
            for key in META_KEYS:
                if isinstance(data, dict) and key in data:
                    metadata[key] = data[key]

        per_file_stats.append((name, len(ids), f"+{len(new_ids)} unique"))

    print("Source files:")
    for name, count, note in per_file_stats:
        print(f"  {name:<24} {count:>7} ids   ({note})")

    duplicates_removed = (
        sum(count for _, count, _ in per_file_stats) - len(merged_ids)
    )
    print(f"\nMerged unique IDs : {len(merged_ids)}")
    print(f"Duplicates removed: {duplicates_removed}")
    if merged_categories:
        total_cat_ids = sum(len(v) for v in merged_categories.values())
        print(f"Categories merged : {len(merged_categories)} ({total_cat_ids} ids)")

    merged_doc = {
        "query": metadata.get("query", ""),
        "page": metadata.get("page", 1),
        "total_downloaded": len(merged_ids),
        "last_update": datetime.now().isoformat(),
        "downloaded_ids": sorted(merged_ids),
    }
    if merged_categories:
        merged_doc["categories"] = {
            cat: sorted(ids) for cat, ids in merged_categories.items()
        }

    output_path = directory / output_name
    if dry_run:
        print(f"\n[dry-run] would write {output_path}")
        return 0

    if output_path.exists():
        backup_path = output_path.with_suffix(
            f".bak-{datetime.now():%Y%m%d%H%M%S}.json"
        )
        shutil.copy2(output_path, backup_path)
        print(f"\nExisting {output_name} backed up to {backup_path.name}")

    atomic_write_json(output_path, merged_doc)
    print(f"Merged result written to {output_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Merge and deduplicate the three Pexels progress JSON files."
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=Path(__file__).resolve().parent,
        help="Directory containing the JSON files (default: project root)",
    )
    parser.add_argument(
        "--output",
        default=".pexels_progress.json",
        help="Merged output file name (default: .pexels_progress.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only report statistics, do not write any file",
    )
    args = parser.parse_args()

    directory = Path(args.directory).resolve()
    if not directory.is_dir():
        print(f"Not a directory: {directory}")
        return 1

    return merge(directory, args.output, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
