"""
Storage Migration Utility
=========================

One-way migration of crawler data from the legacy JSON files into the
SQLite database. The storage backend is selected via STORAGE_BACKEND in
config.env:

    json    historical file layout (.crawler_progress.json /
            .pexels_progress.json / knowledge_base/*.json ...)
    sqlite  single database file (OUTPUT_DIR/crawler_data.db by default)

The json -> sqlite import happens automatically & idempotently on the
first sqlite start (see storage.py ``_migrate_from_json``); use
``to-sqlite --force`` here to re-import after the JSON files were edited
while the sqlite backend was inactive. The original JSON files are kept
untouched as history.

Usage:
    python migrate_storage.py status              # show backend & data stats
    python migrate_storage.py to-sqlite [--force] # json -> sqlite import
    python migrate_storage.py vacuum              # reclaim disk space
"""

import argparse
import sys

from config import CONFIG
from storage import SqliteStorageBackend


def _print_stats(backend: SqliteStorageBackend) -> None:
    stats = backend.get_stats()
    for table, count in stats.items():
        if table == "db_path":
            continue
        print(f"  {table:<22}: {count}")


def cmd_status() -> int:
    print(f"Configured backend (config.env) : {CONFIG.storage_backend}")
    print(f"Output directory                : {CONFIG.output_dir}")

    backend = SqliteStorageBackend()
    db_path = backend.db_path()
    print(f"SQLite database file            : {db_path}")
    if not db_path.exists():
        print("  (database not created yet - it will be created and "
              "auto-imported from JSON on the first sqlite start)")
        return 0

    _print_stats(backend)
    backend.close()
    return 0


def cmd_to_sqlite(force: bool) -> int:
    backend = SqliteStorageBackend()
    print(f"Importing JSON files into {backend.db_path()} "
          f"({'forced re-import' if force else 'idempotent'}) ...")
    backend.ensure_migrated(force=force)
    _print_stats(backend)
    backend.close()
    print("\nDone. Set STORAGE_BACKEND=sqlite in config.env to use it.")
    return 0


def cmd_vacuum() -> int:
    backend = SqliteStorageBackend()
    db_path = backend.db_path()
    if not db_path.exists():
        print(f"SQLite database not found: {db_path}")
        return 1
    before = db_path.stat().st_size
    print(f"Vacuuming {db_path} ...")
    backend.vacuum()
    backend.close()
    after = db_path.stat().st_size
    print(f"Size: {before / 1024 / 1024:.1f} MB -> {after / 1024 / 1024:.1f} MB")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate crawler data from legacy JSON files into the "
                    "sqlite storage backend (see STORAGE_BACKEND in "
                    "config.env)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "status", help="Show the configured backend and data statistics",
    )

    p_sqlite = sub.add_parser(
        "to-sqlite", help="Import legacy JSON files into the SQLite database",
    )
    p_sqlite.add_argument(
        "--force", action="store_true",
        help="Drop the migration marker and re-import even when the "
             "automatic first-run import already happened",
    )

    sub.add_parser(
        "vacuum", help="Reclaim disk space in the SQLite database",
    )

    args = parser.parse_args()
    if args.command == "status":
        return cmd_status()
    if args.command == "to-sqlite":
        return cmd_to_sqlite(args.force)
    if args.command == "vacuum":
        return cmd_vacuum()
    return 1


if __name__ == "__main__":
    sys.exit(main())
