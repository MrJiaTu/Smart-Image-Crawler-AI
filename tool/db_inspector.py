"""
SQLite Database Inspector
=========================

Read-only utility for inspecting the crawler's SQLite database
(STORAGE_BACKEND=sqlite): table list, schema/indexes, data previews and
ad-hoc SELECT queries.

As a class:
    from tool.db_inspector import DbInspector
    inspector = DbInspector()          # resolves the db path from config
    inspector.tables()
    inspector.schema("downloaded_ids")
    inspector.preview("documents", limit=5)
    inspector.query("SELECT platform, COUNT(*) FROM downloaded_ids GROUP BY platform")

As a command line tool:
    python tool/db_inspector.py tables
    python tool/db_inspector.py schema [TABLE]
    python tool/db_inspector.py data TABLE [--limit N] [--where EXPR]
    python tool/db_inspector.py query "SELECT ..."
    python tool/db_inspector.py watch [--interval 5]   # live dashboard
    python tool/db_inspector.py ... --db PATH        # explicit db file
"""

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Allow running both as "python tool/db_inspector.py" and "-m tool.db_inspector"
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import CONFIG  # noqa: E402

# Cell preview length for long values (JSON blobs etc.)
CELL_LIMIT = 80


class DbInspector:
    """Read-only inspector for the crawler SQLite database."""

    def __init__(self, db_path: str = None):
        if db_path:
            self.db_path = Path(db_path)
        else:
            custom = (CONFIG.storage_sqlite_file or "").strip()
            self.db_path = (
                Path(custom) if custom
                else Path(CONFIG.output_dir) / "crawler_data.db"
            )
        self._conn: Optional[sqlite3.Connection] = None

    # ------------------------------------------------------------------ #
    #  Connection                                                        #
    # ------------------------------------------------------------------ #

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            if not self.db_path.exists():
                raise FileNotFoundError(
                    f"Database not found: {self.db_path} "
                    "(run with STORAGE_BACKEND=sqlite first, or use --db)"
                )
            try:
                # Read-only access; fall back to a normal connection when
                # the WAL journal files require write access to open
                self._conn = sqlite3.connect(
                    f"file:{self.db_path}?mode=ro", uri=True,
                )
            except sqlite3.OperationalError:
                self._conn = sqlite3.connect(str(self.db_path))
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ #
    #  Inspection                                                        #
    # ------------------------------------------------------------------ #

    def tables(self) -> List[Dict[str, Any]]:
        """All tables with row counts and creation DDL summary."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
        result: List[Dict[str, Any]] = []
        for (name,) in rows:
            count = conn.execute(
                f'SELECT COUNT(*) FROM "{name}"'
            ).fetchone()[0]
            indexes = conn.execute(
                f"PRAGMA index_list(\"{name}\")"
            ).fetchall()
            result.append({
                "name": name,
                "rows": count,
                "index_count": len(indexes),
            })
        return result

    def schema(self, table: str = None) -> str:
        """Human-readable schema: DDL, columns and indexes.

        When table is None, all tables are described.
        """
        conn = self._get_conn()
        if table is None:
            names = [
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY name"
                )
            ]
            return "\n\n".join(self.schema(name) for name in names)

        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if ddl is None:
            raise ValueError(f"Table not found: {table}")

        lines = [f"=== {table} ===", ddl[0]]

        columns = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        lines.append(f"\nColumns ({len(columns)}):")
        for _, col_name, col_type, notnull, default, pk in columns:
            flags = []
            if pk:
                flags.append("PRIMARY KEY")
            if notnull:
                flags.append("NOT NULL")
            if default is not None:
                flags.append(f"DEFAULT {default}")
            flag_str = f"  [{', '.join(flags)}]" if flags else ""
            lines.append(f"  - {col_name} {col_type}{flag_str}")

        indexes = conn.execute(f'PRAGMA index_list("{table}")').fetchall()
        lines.append(f"\nIndexes ({len(indexes)}):")
        if not indexes:
            lines.append("  (none)")
        for _, idx_name, unique, origin, _partial in indexes:
            cols = [
                r[2] for r in conn.execute(
                    f'PRAGMA index_info("{idx_name}")'
                ).fetchall()
            ]
            kind = {"pk": "primary-key", "u": "unique", "c": "created"}
            lines.append(
                f"  - {idx_name} ({', '.join(cols)}) "
                f"unique={bool(unique)} origin={kind.get(origin, origin)}"
            )
        return "\n".join(lines)

    def preview(self, table: str, limit: int = 10,
                where: str = None) -> str:
        """Formatted preview of table rows (long values truncated)."""
        conn = self._get_conn()
        sql = f'SELECT * FROM "{table}"'
        if where:
            sql += f" WHERE {where}"
        sql += f" LIMIT {int(limit)}"
        try:
            rows = conn.execute(sql).fetchall()
        except sqlite3.OperationalError as e:
            raise ValueError(f"Invalid query on '{table}': {e}")
        columns = [d[0] for d in conn.execute(sql).description]
        return self._format_table(columns, rows)

    def query(self, sql: str) -> str:
        """Run a read-only SQL statement (SELECT / PRAGMA only)."""
        stripped = sql.strip().rstrip(";").strip()
        head = stripped.split(None, 1)[0].lower() if stripped else ""
        if head not in ("select", "pragma", "with", "explain"):
            raise ValueError(
                "Only read-only statements are allowed "
                "(SELECT / PRAGMA / WITH / EXPLAIN)"
            )
        conn = self._get_conn()
        cursor = conn.execute(stripped)
        columns = [d[0] for d in cursor.description] if cursor.description \
            else []
        return self._format_table(columns, cursor.fetchall())

    def snapshot(self) -> Dict[str, Any]:
        """One-shot statistics snapshot for the watch dashboard."""
        conn = self._get_conn()
        tables = {}
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ):
            tables[name] = conn.execute(
                f'SELECT COUNT(*) FROM "{name}"'
            ).fetchone()[0]
        latest = conn.execute(
            "SELECT name, updated_at FROM documents "
            "ORDER BY updated_at DESC LIMIT 3"
        ).fetchall()
        return {
            "db_size": self.db_path.stat().st_size,
            "tables": tables,
            "latest_documents": latest,
        }

    # ------------------------------------------------------------------ #
    #  Formatting                                                        #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _format_table(columns: List[str], rows: List[tuple]) -> str:
        if not columns:
            return "(statement returned no rows)"
        cells = [
            [DbInspector._cell(row[i]) for i in range(len(columns))]
            for row in rows
        ]
        widths = [
            max(len(col), *(len(c[i]) for c in cells) if cells else 0)
            for i, col in enumerate(columns)
        ]
        header = " | ".join(
            col.ljust(widths[i]) for i, col in enumerate(columns)
        )
        sep = "-+-".join("-" * w for w in widths)
        body = "\n".join(
            " | ".join(cell[i].ljust(widths[i]) for i in range(len(columns)))
            for cell in cells
        )
        return f"{header}\n{sep}\n{body}\n({len(rows)} row(s))"

    @staticmethod
    def _cell(value: Any) -> str:
        text = "" if value is None else str(value)
        text = text.replace("\n", "\\n")
        if len(text) > CELL_LIMIT:
            text = text[:CELL_LIMIT] + f"... (+{len(text) - CELL_LIMIT} chars)"
        return text


# ------------------------------------------------------------------ #
#  Watch mode                                                          #
# ------------------------------------------------------------------ #

def _render_watch(inspector: DbInspector, snap: Dict[str, Any],
                  last: Optional[Dict[str, Any]], interval: float) -> None:
    lines = [
        f"SQLite watch | {inspector.db_path}",
        f"size: {snap['db_size'] / 1024 / 1024:.1f} MB   "
        f"refresh: {interval:g}s   {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    for name, count in snap["tables"].items():
        delta = ""
        if last and name in last["tables"]:
            diff = count - last["tables"][name]
            if diff > 0:
                delta = f"  (+{diff})"
            elif diff < 0:
                delta = f"  ({diff})"
        lines.append(f"  {name:<24} {count:>10,}{delta}")
    lines.append("")
    lines.append("Latest document writes:")
    for name, updated in snap["latest_documents"]:
        lines.append(f"  {name:<28} {updated}")
    lines.append("")
    lines.append("Ctrl+C to stop.")
    os.system("cls" if os.name == "nt" else "clear")
    print("\n".join(lines))


def _run_watch(inspector: DbInspector, interval: float,
               count: Optional[int]) -> None:
    last: Optional[Dict[str, Any]] = None
    shown = 0
    try:
        while True:
            snap = inspector.snapshot()
            _render_watch(inspector, snap, last, interval)
            last = snap
            shown += 1
            if count is not None and shown >= count:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nWatch stopped.")


# ------------------------------------------------------------------ #
#  CLI                                                                 #
# ------------------------------------------------------------------ #

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect the crawler SQLite database "
                    "(tables, schema, data)."
    )
    parser.add_argument(
        "--db", default=None,
        help="Database file path (default: resolved from config.env)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("tables", help="List tables with row counts")

    p_schema = sub.add_parser(
        "schema", help="Show table structure and indexes",
    )
    p_schema.add_argument(
        "table", nargs="?", default=None,
        help="Table name (default: all tables)",
    )

    p_data = sub.add_parser("data", help="Preview rows of a table")
    p_data.add_argument("table", help="Table name")
    p_data.add_argument("--limit", type=int, default=10, help="Max rows")
    p_data.add_argument(
        "--where", default=None,
        help='Optional WHERE clause, e.g. "platform=\'pexels\'"',
    )

    p_query = sub.add_parser("query", help="Run a read-only SELECT query")
    p_query.add_argument("sql", help="SQL statement (SELECT/PRAGMA only)")

    p_watch = sub.add_parser(
        "watch", help="Real-time monitoring dashboard",
    )
    p_watch.add_argument(
        "--interval", type=float, default=5.0,
        help="Refresh interval in seconds (default: 5)",
    )
    p_watch.add_argument(
        "--count", type=int, default=None,
        help="Stop after this many samples (default: run until Ctrl+C)",
    )

    args = parser.parse_args()
    inspector = DbInspector(args.db)
    try:
        print(f"Database: {inspector.db_path}")
        if args.command == "tables":
            for t in inspector.tables():
                print(f"  {t['name']:<20} {t['rows']:>10} rows   "
                      f"indexes: {t['index_count']}")
        elif args.command == "schema":
            print(inspector.schema(args.table))
        elif args.command == "data":
            print(inspector.preview(args.table, args.limit, args.where))
        elif args.command == "query":
            print(inspector.query(args.sql))
        elif args.command == "watch":
            _run_watch(inspector, args.interval, args.count)
        return 0
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        inspector.close()


if __name__ == "__main__":
    sys.exit(main())
