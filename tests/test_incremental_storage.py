"""Regression tests for evaluation batches and split SQLite checkpoints."""

import sqlite3
from unittest.mock import patch

from tests.support import CrawlerTestCase
from storage import JsonStorageBackend, SqliteStorageBackend


class IncrementalStorageTests(CrawlerTestCase):
    def setUp(self):
        super().setUp()
        self.json = JsonStorageBackend()
        self.db = SqliteStorageBackend()
        self.addCleanup(self.db.close)

    def test_batch_merges_migrated_records_without_a_full_scan(self):
        original = {"keep.jpg": {"score": 7}, "update.jpg": {"score": 2}}
        self.json.save_evaluations(original)
        conn = self.db._get_conn()
        before = conn.total_changes
        statements = []
        batch = {"update.jpg": {"score": 8}, "新.jpg": {"score": 9}}
        conn.set_trace_callback(statements.append)
        try:
            self.db.save_evaluation_batch(batch)
            self.db.save_evaluation_batch({})
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(conn.total_changes - before, 2)
        sql = [s.strip().upper() for s in statements]
        self.assertFalse(any(s.startswith(("SELECT", "DELETE")) for s in sql))
        self.assertEqual(sql.count("COMMIT"), 1)
        self.db.close()
        self.assertEqual(self.db.load_evaluations(), original | batch)
        self.assertEqual(self.json.load_evaluations(), original)

    def test_batch_and_snapshot_have_distinct_semantics(self):
        for backend in (self.json, self.db):
            with self.subTest(backend=backend.backend_name):
                backend.save_evaluation("a.jpg", {"score": 3})
                backend.save_evaluation_batch({"b.jpg": {"score": 5}})
                self.assertEqual(set(backend.load_evaluations()), {"a.jpg", "b.jpg"})
                backend.save_evaluations({"b.jpg": {"score": 9}})
                self.assertEqual(backend.load_evaluations(), {"b.jpg": {"score": 9}})
                backend.save_evaluations({})
                self.assertEqual(backend.load_evaluations(), {})

    def test_failed_batch_rolls_back_before_next_write(self):
        original = {"a.jpg": {"score": 3}}
        self.db.save_evaluations(original)
        self.db._get_conn().execute("""
            CREATE TEMP TRIGGER reject_insert BEFORE INSERT ON evaluations
            WHEN NEW.filename = 'bad.jpg'
            BEGIN SELECT RAISE(ABORT, 'rejected'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "rejected"):
            self.db.save_evaluation_batch({"a.jpg": {"score": 9}, "bad.jpg": {}})
        self.assertEqual(self.db.load_evaluations(), original)
        self.db.save_evaluation("next.jpg", {})
        self.db.close()
        self.assertEqual(self.db.load_evaluations(), original | {"next.jpg": {}})

    def test_split_progress_reuses_rows_and_removes_stale_keys(self):
        doc = {
            "current_iteration": 2,
            "effectiveness_history": [{"result": "good"}, {"result": "poor"}],
            "category_downloaded_ids": {"cats": {"ids": [1, 2, 2]}},
            "keyword_mapping": {"cat": ["1.jpg"], "kitten": ["2.jpg"]},
        }
        self.json.save_document("crawler_progress", doc)
        self.assertEqual(self.db.load_document("crawler_progress"), doc)
        self.db.save_document("crawler_progress", doc)
        conn = self.db._get_conn()
        before = conn.total_changes
        self.db.save_document("crawler_progress", doc)
        # At most the documents row (checkpoint timestamp) needs a write.
        self.assertLessEqual(conn.total_changes - before, 1)
        doc.update(
            effectiveness_history=[{"result": "new"}],
            category_downloaded_ids={"cats": ["2", "3"]},
            keyword_mapping={"kitten": ["3.jpg"]},
        )
        self.db.save_document("crawler_progress", doc)
        self.db.close()
        restored = self.db.load_document("crawler_progress")
        self.assertCountEqual(restored["category_downloaded_ids"]["cats"], ["2", "3"])
        self.assertEqual(restored["keyword_mapping"], doc["keyword_mapping"])
        self.assertEqual(restored["effectiveness_history"], doc["effectiveness_history"])

    def test_large_metadata_does_not_split_a_checkpoint_twice(self):
        doc = {"metadata": "x" * 100, "category_downloaded_ids": {"dogs": ["1"]}}
        self.json.save_document("crawler_progress", doc)
        with patch("storage._PROGRESS_SPLIT_THRESHOLD", 50):
            for _ in range(2):
                restored = self.db.load_document("crawler_progress")
                self.assertEqual(restored["category_downloaded_ids"], {"dogs": ["1"]})
                self.db.close()

    def test_bad_checkpoint_rolls_back_all_progress_tables(self):
        doc = {"current_iteration": 1, "category_downloaded_ids": {"cats": ["1"]}}
        self.db.save_document("crawler_progress", doc)
        previous = self.db.load_document("crawler_progress")
        with self.assertRaises(TypeError):
            self.db.save_document("crawler_progress", {
                "current_iteration": 2,
                "keyword_mapping": {"bad": object()},
            })
        self.db.save_evaluation("ok.jpg", {})
        self.db.close()
        self.assertEqual(self.db.load_document("crawler_progress"), previous)
