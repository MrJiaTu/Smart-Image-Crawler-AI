"""
Storage Layer
==============

Unified persistence layer for crawler records and all structured data.

Two interchangeable backends are selected via config.env STORAGE_BACKEND:
  - json   : keeps the historical file layout and format (default)
  - sqlite : single database file (OUTPUT_DIR/crawler_data.db by default)

On the first run with the sqlite backend, existing JSON data is migrated
into the database automatically (one-time, idempotent); the original JSON
files are kept untouched as history.
"""

import os
import json
import sqlite3
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional

from config import CONFIG

logger = logging.getLogger(__name__)

# Known platforms whose per-platform progress files hold downloaded IDs
PLATFORMS = ("pexels", "unsplash")

# crawler_progress document splitting: the big fields are kept in dedicated
# tables so the documents row stays small and cheap to rewrite on every
# save (the historical single-blob layout grew to hundreds of MB).
_PROGRESS_DOC = "crawler_progress"
_PROGRESS_KV_FIELDS = (
    "keyword_mapping", "keyword_duplicate_rates", "keyword_to_category",
)
_PROGRESS_SPLIT_FIELDS = (
    "effectiveness_history", "category_downloaded_ids", *_PROGRESS_KV_FIELDS,
)
# Legacy fields no longer consumed by ProgressManager; dropped on split
_PROGRESS_LEGACY_FIELDS = ("keyword_status",)
# Blob size (characters) above which an unsplit progress document is
# automatically split into the dedicated tables at startup
_PROGRESS_SPLIT_THRESHOLD = 1_000_000

# Document registry: logical document name -> JSON file path.
# Paths are resolved lazily so runtime OUTPUT_DIR overrides are respected.
def _document_path(name: str) -> Optional[Path]:
    output_dir = Path(CONFIG.output_dir)
    kb_dir = Path(CONFIG.knowledge_base_dir)
    mapping = {
        "crawler_progress": output_dir / ".crawler_progress.json",
        "criteria_history": output_dir / ".evaluations" / "criteria_history.json",
        "pending_review": output_dir / ".evaluations" / "pending_review.json",
        "deleted_images": output_dir / ".evaluations" / "deleted_images.json",
        "keywords": kb_dir / "keywords.json",
        "feedback": kb_dir / "feedback.json",
        "memory": kb_dir / "memory.json",
        "live_instructions": kb_dir / "live_instructions.json",
        "references": output_dir / ".references" / "references.json",
    }
    return mapping.get(name)


def _platform_progress_path(platform: str) -> Path:
    return Path(CONFIG.output_dir) / f".{platform}_progress.json"


def _evaluation_results_path() -> Path:
    return Path(CONFIG.output_dir) / ".evaluations" / "evaluation_results.json"


def _atomic_write_json(file_path: Path, data: Any) -> None:
    """Atomically write a JSON file (tmp file + replace)."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = file_path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, file_path)


def _read_json_file(file_path: Path) -> Optional[Any]:
    """Read a JSON file; return None when missing or unreadable."""
    if not file_path.exists():
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Cannot read storage file %s: %s", file_path, e)
        return None


# ------------------------------------------------------------------ #
#  Backend interface                                                   #
# ------------------------------------------------------------------ #

class StorageBackend(ABC):
    """Common persistence interface for all crawler data."""

    backend_name: str = "abstract"

    # ---- generic documents ------------------------------------------- #

    @abstractmethod
    def load_document(self, name: str, default: Any = None) -> Any:
        """Load a named document; return default when absent."""

    @abstractmethod
    def save_document(self, name: str, data: Any) -> None:
        """Persist a named document wholesale."""

    @abstractmethod
    def delete_document(self, name: str) -> None:
        """Remove a named document (no-op when absent)."""

    # ---- platform crawler records ------------------------------------ #

    @abstractmethod
    def load_platform_progress(self, platform: str) -> Optional[Dict]:
        """Full per-platform progress dict including downloaded_ids."""

    @abstractmethod
    def save_platform_progress(self, platform: str, progress: Dict) -> None:
        """Persist per-platform progress (append-only for IDs)."""

    @abstractmethod
    def remove_platform_progress(self, platform: str) -> None:
        """Drop progress metadata once a keyword target is met; IDs stay."""

    @abstractmethod
    def load_all_platform_ids(self) -> Dict[str, List[str]]:
        """Historical downloaded IDs per platform."""

    # ---- image evaluation results ------------------------------------ #

    @abstractmethod
    def load_evaluations(self) -> Dict:
        """All evaluation records keyed by filename."""

    @abstractmethod
    def save_evaluations(self, evaluations: Dict) -> None:
        """Persist the evaluation map (upsert + drop removed entries)."""

    def save_evaluation_batch(self, records: Dict) -> None:
        """Upsert the supplied filenames, preserving all other records."""
        if not records:
            return
        evaluations = self.load_evaluations()
        evaluations.update(records)
        self.save_evaluations(evaluations)

    def save_evaluation(self, filename: str, record: Dict) -> None:
        """Upsert a single evaluation record."""
        self.save_evaluation_batch({filename: record})

    def delete_evaluation(self, filename: str) -> None:
        """Remove a single evaluation record (bulk-save fallback)."""
        evaluations = self.load_evaluations()
        if filename in evaluations:
            del evaluations[filename]
            self.save_evaluations(evaluations)

    def close(self) -> None:
        """Release underlying resources (optional)."""


# ------------------------------------------------------------------ #
#  JSON backend (historical file layout, zero behavior change)         #
# ------------------------------------------------------------------ #

class JsonStorageBackend(StorageBackend):
    """File-based backend preserving the original JSON layout."""

    backend_name = "json"

    # ---- documents ---------------------------------------------------- #

    def load_document(self, name: str, default: Any = None) -> Any:
        path = _document_path(name)
        if path is None:
            logger.warning("Unknown storage document name: %s", name)
            return default
        data = _read_json_file(path)
        return default if data is None else data

    def save_document(self, name: str, data: Any) -> None:
        path = _document_path(name)
        if path is None:
            logger.error("Cannot save unknown storage document: %s", name)
            return
        _atomic_write_json(path, data)

    def delete_document(self, name: str) -> None:
        path = _document_path(name)
        if path is None or not path.exists():
            return
        try:
            path.unlink()
        except OSError as e:
            logger.warning("Failed to remove %s: %s", path, e)

    # ---- platform crawler records -------------------------------------- #

    def load_platform_progress(self, platform: str) -> Optional[Dict]:
        data = _read_json_file(_platform_progress_path(platform))
        if data is not None and not isinstance(data, dict):
            logger.warning("[%s] Corrupt progress file, resetting", platform)
            return None
        return data

    def save_platform_progress(self, platform: str, progress: Dict) -> None:
        _atomic_write_json(_platform_progress_path(platform), progress)

    def remove_platform_progress(self, platform: str) -> None:
        file_path = _platform_progress_path(platform)
        file_path.unlink(missing_ok=True)

    def load_all_platform_ids(self) -> Dict[str, List[str]]:
        result: Dict[str, List[str]] = {}
        for platform in PLATFORMS:
            data = self.load_platform_progress(platform)
            if data:
                result[platform] = [
                    str(vid) for vid in data.get("downloaded_ids", [])
                ]
        return result

    # ---- evaluations ---------------------------------------------------- #

    def load_evaluations(self) -> Dict:
        data = _read_json_file(_evaluation_results_path())
        return data if isinstance(data, dict) else {}

    def save_evaluations(self, evaluations: Dict) -> None:
        _atomic_write_json(_evaluation_results_path(), evaluations)


# ------------------------------------------------------------------ #
#  SQLite backend                                                      #
# ------------------------------------------------------------------ #

class SqliteStorageBackend(StorageBackend):
    """Single-file database backend with append-only ID history."""

    backend_name = "sqlite"

    def __init__(self):
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = Lock()

    # ---- connection management ----------------------------------------- #

    def _db_path(self) -> Path:
        custom = (CONFIG.storage_sqlite_file or "").strip()
        if custom:
            return Path(custom)
        return Path(CONFIG.output_dir) / "crawler_data.db"

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            db_path = self._db_path()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(db_path), check_same_thread=False,
            )
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._create_tables(self._conn)
            self._migrate_from_json(self._conn)
            self._split_crawler_progress_if_needed(self._conn)
            logger.info("SQLite storage ready: %s", db_path)
        return self._conn

    @staticmethod
    def _create_tables(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
                name       TEXT PRIMARY KEY,
                data       TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS downloaded_ids (
                platform   TEXT NOT NULL,
                photo_id   TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (platform, photo_id)
            );
            CREATE TABLE IF NOT EXISTS evaluations (
                filename   TEXT PRIMARY KEY,
                data       TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS progress_history (
                seq  INTEGER PRIMARY KEY AUTOINCREMENT,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS progress_category_ids (
                category TEXT NOT NULL,
                photo_id TEXT NOT NULL,
                PRIMARY KEY (category, photo_id)
            );
            CREATE TABLE IF NOT EXISTS progress_kv (
                field TEXT NOT NULL,
                key   TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (field, key)
            );
            """
        )
        conn.commit()

    # ---- one-time migration from legacy JSON files ---------------------- #

    def _migrate_from_json(self, conn: sqlite3.Connection) -> None:
        """Import existing JSON data on the first sqlite run (idempotent)."""
        row = conn.execute(
            "SELECT 1 FROM documents WHERE name = ?", ("_migration_done",)
        ).fetchone()
        if row:
            return

        now = datetime.now().isoformat()
        migrated_docs = 0
        migrated_ids = 0
        migrated_evals = 0

        # Per-platform download progress + ID history
        for platform in PLATFORMS:
            data = _read_json_file(_platform_progress_path(platform))
            if not isinstance(data, dict):
                continue
            ids = [str(vid) for vid in data.pop("downloaded_ids", [])]
            if data:
                conn.execute(
                    "INSERT OR REPLACE INTO documents(name, data, updated_at) "
                    "VALUES (?, ?, ?)",
                    (f"platform_progress:{platform}",
                     json.dumps(data, ensure_ascii=False), now),
                )
                migrated_docs += 1
            if ids:
                conn.executemany(
                    "INSERT OR IGNORE INTO downloaded_ids"
                    "(platform, photo_id, created_at) VALUES (?, ?, ?)",
                    [(platform, pid, now) for pid in ids],
                )
                migrated_ids += len(ids)

        # Evaluation results
        eval_path = Path(CONFIG.output_dir) / ".evaluations" / "evaluation_results.json"
        eval_data = _read_json_file(eval_path)
        if isinstance(eval_data, dict) and eval_data:
            conn.executemany(
                "INSERT OR REPLACE INTO evaluations"
                "(filename, data, updated_at) VALUES (?, ?, ?)",
                [(fname, json.dumps(rec, ensure_ascii=False), now)
                 for fname, rec in eval_data.items()],
            )
            migrated_evals = len(eval_data)

        # Remaining JSON documents
        for name in (
            "crawler_progress", "criteria_history", "pending_review",
            "deleted_images", "keywords", "feedback", "memory",
            "live_instructions", "references",
        ):
            data = _read_json_file(_document_path(name))
            if data is None:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO documents(name, data, updated_at) "
                "VALUES (?, ?, ?)",
                (name, json.dumps(data, ensure_ascii=False), now),
            )
            migrated_docs += 1

        conn.execute(
            "INSERT OR REPLACE INTO documents(name, data, updated_at) "
            "VALUES (?, ?, ?)",
            ("_migration_done", json.dumps({
                "migrated_at": now,
                "documents": migrated_docs,
                "downloaded_ids": migrated_ids,
                "evaluations": migrated_evals,
            }), now),
        )
        conn.commit()
        if migrated_docs or migrated_ids or migrated_evals:
            logger.info(
                "Storage migration (json -> sqlite): %d document(s), "
                "%d downloaded ID(s), %d evaluation(s) imported; "
                "original JSON files kept as history",
                migrated_docs, migrated_ids, migrated_evals,
            )

    # ---- crawler_progress split storage ---------------------------------- #

    def _split_crawler_progress_if_needed(
        self, conn: sqlite3.Connection,
    ) -> None:
        """One-time split of an oversized monolithic crawler_progress blob.

        Legacy databases keep the whole progress document in one row; when
        that row exceeds the threshold it is redistributed over the
        dedicated tables so subsequent saves stay small.
        """
        row = conn.execute(
            "SELECT length(data) FROM documents WHERE name = ?",
            (_PROGRESS_DOC,),
        ).fetchone()
        if row is None or row[0] <= _PROGRESS_SPLIT_THRESHOLD:
            return
        raw = conn.execute(
            "SELECT data FROM documents WHERE name = ?", (_PROGRESS_DOC,)
        ).fetchone()[0]
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Corrupt oversized crawler_progress blob, skipped")
            return
        # Even after splitting, metadata alone can exceed the threshold.
        # Splitting it again would clear the already populated child tables.
        if not isinstance(doc, dict) or not any(
            k in doc for k in _PROGRESS_SPLIT_FIELDS
        ):
            return
        logger.info(
            "Splitting oversized crawler_progress blob (%.1f MB) into "
            "dedicated tables...", row[0] / 1024 / 1024,
        )
        self._write_split_progress(conn, doc)

    def _write_split_progress(
        self, conn: sqlite3.Connection, doc: Dict,
    ) -> None:
        """Persist a crawler_progress dict in split form (caller locks)."""
        now = datetime.now().isoformat()

        history = doc.pop("effectiveness_history", []) or []
        category_ids = doc.pop("category_downloaded_ids", {}) or {}
        for legacy_key in _PROGRESS_LEGACY_FIELDS:
            doc.pop(legacy_key, None)
        kv_fields = {
            field: doc.pop(field, {}) or {} for field in _PROGRESS_KV_FIELDS
        }

        # A failed serialization or SQL statement must roll back the whole
        # checkpoint, including the metadata and all three child tables.
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO documents(name, data, updated_at) "
                "VALUES (?, ?, ?)",
                (_PROGRESS_DOC, json.dumps(doc, ensure_ascii=False), now),
            )

            # Use stable positions, preserving order even if a task restarts
            # with a shorter history or edits an earlier snapshot.
            conn.execute(
                "DELETE FROM progress_history WHERE seq > ?", (len(history),)
            )
            conn.executemany(
                "INSERT INTO progress_history(seq, data) VALUES (?, ?) "
                "ON CONFLICT(seq) DO UPDATE SET data = excluded.data "
                "WHERE data != excluded.data",
                ((seq, json.dumps(entry, ensure_ascii=False))
                 for seq, entry in enumerate(history, 1)),
            )

            # Diff the ID ledger in memory instead of rewriting every index
            # entry. Old checkpoints may wrap a list as {"ids": [...]}.
            added = {}
            for category, ids in category_ids.items():
                if isinstance(ids, dict):
                    ids = ids.get("ids", [])
                added[str(category)] = set(map(str, ids))
            removed = []
            existing_ids = conn.execute(
                "SELECT category, photo_id FROM progress_category_ids"
            )
            for category, pid in existing_ids:
                if pid in added.get(category, ()):
                    added[category].remove(pid)
                else:
                    removed.append((category, pid))
            conn.executemany(
                "DELETE FROM progress_category_ids WHERE category = ? AND photo_id = ?",
                removed,
            )
            conn.executemany(
                "INSERT INTO progress_category_ids(category, photo_id) VALUES (?, ?)",
                ((category, pid) for category, ids in added.items() for pid in ids),
            )

            for field, mapping in kv_fields.items():
                existing = conn.execute(
                    "SELECT key FROM progress_kv WHERE field = ?", (field,),
                )
                stale = {row[0] for row in existing}.difference(map(str, mapping))
                conn.executemany(
                    "DELETE FROM progress_kv WHERE field = ? AND key = ?",
                    ((field, key) for key in stale),
                )
                conn.executemany(
                    "INSERT INTO progress_kv(field, key, value) VALUES (?, ?, ?) "
                    "ON CONFLICT(field, key) DO UPDATE SET value = excluded.value "
                    "WHERE value != excluded.value",
                    ((field, str(key), json.dumps(value, ensure_ascii=False))
                     for key, value in mapping.items()),
                )

    def _load_crawler_progress(self, default: Any) -> Any:
        """Reassemble the crawler_progress document from split storage."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT data FROM documents WHERE name = ?",
                (_PROGRESS_DOC,),
            ).fetchone()
            if row is None:
                return default
            try:
                doc = json.loads(row[0])
            except json.JSONDecodeError:
                logger.warning(
                    "Corrupt sqlite document '%s', using default",
                    _PROGRESS_DOC,
                )
                return default
            if not isinstance(doc, dict):
                return doc
            # Unsplit legacy blob (below the compaction threshold): use as
            # is; it is rewritten in split form on the next save
            if any(k in doc for k in _PROGRESS_SPLIT_FIELDS):
                return doc

            doc["effectiveness_history"] = [
                json.loads(data) for (data,) in conn.execute(
                    "SELECT data FROM progress_history ORDER BY seq"
                )
            ]
            category_ids: Dict[str, List[str]] = {}
            for category, photo_id in conn.execute(
                "SELECT category, photo_id FROM progress_category_ids"
            ):
                category_ids.setdefault(category, []).append(photo_id)
            doc["category_downloaded_ids"] = category_ids
            for field in _PROGRESS_KV_FIELDS:
                doc[field] = {
                    key: json.loads(value)
                    for key, value in conn.execute(
                        "SELECT key, value FROM progress_kv "
                        "WHERE field = ?",
                        (field,),
                    )
                }
            return doc

    # ---- documents ------------------------------------------------------- #

    def load_document(self, name: str, default: Any = None) -> Any:
        if name == _PROGRESS_DOC:
            return self._load_crawler_progress(default)
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT data FROM documents WHERE name = ?", (name,)
            ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            logger.warning("Corrupt sqlite document '%s', using default", name)
            return default

    def save_document(self, name: str, data: Any) -> None:
        if name == _PROGRESS_DOC and isinstance(data, dict):
            with self._lock:
                conn = self._get_conn()
                self._write_split_progress(conn, dict(data))
            return
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT OR REPLACE INTO documents(name, data, updated_at) "
                "VALUES (?, ?, ?)",
                (name, json.dumps(data, ensure_ascii=False),
                 datetime.now().isoformat()),
            )
            conn.commit()

    def delete_document(self, name: str) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.execute("DELETE FROM documents WHERE name = ?", (name,))
            if name == _PROGRESS_DOC:
                conn.execute("DELETE FROM progress_history")
                conn.execute("DELETE FROM progress_category_ids")
                conn.execute("DELETE FROM progress_kv")
            conn.commit()

    # ---- platform crawler records ----------------------------------------- #

    def load_platform_progress(self, platform: str) -> Optional[Dict]:
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT data FROM documents WHERE name = ?",
                (f"platform_progress:{platform}",),
            ).fetchone()
            ids = conn.execute(
                "SELECT photo_id FROM downloaded_ids WHERE platform = ?",
                (platform,),
            ).fetchall()
        if row is None and not ids:
            return None
        try:
            progress = json.loads(row[0]) if row else {}
        except json.JSONDecodeError:
            progress = {}
        progress.setdefault("query", "")
        progress.setdefault("page", 1)
        progress.setdefault("total_downloaded", 0)
        progress.setdefault("last_update", None)
        progress["downloaded_ids"] = [r[0] for r in ids]
        return progress

    def save_platform_progress(self, platform: str, progress: Dict) -> None:
        ids = [str(vid) for vid in progress.get("downloaded_ids", [])]
        meta = {k: v for k, v in progress.items() if k != "downloaded_ids"}
        now = datetime.now().isoformat()
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT OR REPLACE INTO documents(name, data, updated_at) "
                "VALUES (?, ?, ?)",
                (f"platform_progress:{platform}",
                 json.dumps(meta, ensure_ascii=False), now),
            )
            if ids:
                # Append-only history: existing IDs are never overwritten
                conn.executemany(
                    "INSERT OR IGNORE INTO downloaded_ids"
                    "(platform, photo_id, created_at) VALUES (?, ?, ?)",
                    [(platform, pid, now) for pid in ids],
                )
            conn.commit()

    def remove_platform_progress(self, platform: str) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "DELETE FROM documents WHERE name = ?",
                (f"platform_progress:{platform}",),
            )
            conn.commit()

    def load_all_platform_ids(self) -> Dict[str, List[str]]:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT platform, photo_id FROM downloaded_ids"
            ).fetchall()
        result: Dict[str, List[str]] = {}
        for platform, photo_id in rows:
            result.setdefault(platform, []).append(photo_id)
        return result

    # ---- evaluations -------------------------------------------------------- #

    def load_evaluations(self) -> Dict:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT filename, data FROM evaluations"
            ).fetchall()
        evaluations: Dict = {}
        for filename, data in rows:
            try:
                evaluations[filename] = json.loads(data)
            except json.JSONDecodeError:
                logger.warning("Corrupt sqlite evaluation row: %s", filename)
        return evaluations

    @staticmethod
    def _upsert_evaluations(conn: sqlite3.Connection, records: Dict) -> None:
        now = datetime.now().isoformat()
        conn.executemany(
            "INSERT INTO evaluations(filename, data, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(filename) DO UPDATE SET "
            "data = excluded.data, updated_at = excluded.updated_at",
            ((fname, json.dumps(rec, ensure_ascii=False), now)
             for fname, rec in records.items()),
        )

    def save_evaluation_batch(self, records: Dict) -> None:
        """Persist one review batch in a single transaction."""
        if not records:
            return
        with self._lock, self._get_conn() as conn:
            self._upsert_evaluations(conn, records)

    def save_evaluations(self, evaluations: Dict) -> None:
        with self._lock, self._get_conn() as conn:
            self._upsert_evaluations(conn, evaluations)
            # Drop rows removed from the in-memory map (e.g. deleted images)
            existing = {
                r[0] for r in conn.execute(
                    "SELECT filename FROM evaluations"
                ).fetchall()
            }
            removed = existing - set(evaluations.keys())
            if removed:
                conn.executemany(
                    "DELETE FROM evaluations WHERE filename = ?",
                    [(fname,) for fname in removed],
                )

    def delete_evaluation(self, filename: str) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "DELETE FROM evaluations WHERE filename = ?", (filename,)
            )
            conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ---- migration interoperability (json -> sqlite) ---------------------- #

    def db_path(self) -> Path:
        """Resolved database file path (does not create anything)."""
        return self._db_path()

    def vacuum(self) -> None:
        """Reclaim disk space after bulk rewrites (e.g. compaction)."""
        with self._lock:
            conn = self._get_conn()
            conn.commit()  # VACUUM cannot run inside an open transaction
            conn.execute("VACUUM")

    def get_stats(self) -> Dict[str, Any]:
        """Row counts per table plus the resolved database path."""
        with self._lock:
            conn = self._get_conn()
            stats: Dict[str, Any] = {"db_path": str(self._db_path())}
            for table in (
                "documents", "downloaded_ids", "evaluations",
                "progress_history", "progress_category_ids", "progress_kv",
            ):
                stats[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
        return stats

    def ensure_migrated(self, force: bool = False) -> None:
        """Make sure legacy JSON data has been imported into the database.

        Normally this happens automatically on the first sqlite start;
        force=True drops the migration marker and re-imports, which is
        useful after the JSON files were edited while the sqlite backend
        was inactive.
        """
        with self._lock:
            conn = self._get_conn()
            if force:
                conn.execute(
                    "DELETE FROM documents WHERE name = ?",
                    ("_migration_done",),
                )
                conn.commit()
                self._migrate_from_json(conn)


# ------------------------------------------------------------------ #
#  Factory                                                             #
# ------------------------------------------------------------------ #

_backend: Optional[StorageBackend] = None
_backend_lock = Lock()


def get_storage() -> StorageBackend:
    """Return the process-wide storage backend selected in config.env."""
    global _backend
    with _backend_lock:
        if _backend is None:
            if CONFIG.storage_backend == "sqlite":
                _backend = SqliteStorageBackend()
            else:
                _backend = JsonStorageBackend()
            logger.info("Storage backend: %s", _backend.backend_name)
        return _backend


def reset_storage() -> None:
    """Close and clear the cached backend (used by tests)."""
    global _backend
    with _backend_lock:
        if _backend is not None:
            _backend.close()
            _backend = None
