import hashlib
import os
from pathlib import Path

from tests.support import CrawlerTestCase
from config import CONFIG
from main_controller import SmartImageCrawler


class ResumeTests(CrawlerTestCase):
    def test_checkpoint_preserves_parsed_document_version(self):
        crawler = SmartImageCrawler()
        doc = Path(CONFIG.docs_dir) / "brief.txt"
        doc.write_text("cats")
        crawler._current_keywords = ["cats"]
        parsed = crawler._compute_docs_fingerprint()
        crawler.progress_manager.requirement_fingerprint = parsed
        stat = doc.stat()
        doc.write_text("dogs")
        os.utime(doc, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        crawler._save_progress()

        resumed = SmartImageCrawler()
        self.assertTrue(resumed._load_progress())
        self.assertEqual(resumed.progress_manager.requirement_fingerprint, parsed)
        self.assertTrue(resumed._detect_requirement_change())

    def test_legacy_fingerprint_migrates_only_if_inputs_match(self):
        crawler = SmartImageCrawler()
        doc = Path(CONFIG.docs_dir) / "brief.txt"
        doc.write_text("cats")
        old = f"brief.txt:4:{int(doc.stat().st_mtime)}"
        pm = crawler.progress_manager
        self.assertTrue(crawler._detect_requirement_change())
        pm.requirement_fingerprint = hashlib.md5(old.encode()).hexdigest()
        self.assertFalse(crawler._detect_requirement_change())
        self.assertEqual(pm.requirement_fingerprint, crawler._compute_docs_fingerprint())
        doc.write_text("cats plus dogs")
        self.assertTrue(crawler._detect_requirement_change())

    def test_generated_files_do_not_trigger_reparse(self):
        crawler = SmartImageCrawler()
        docs = Path(CONFIG.docs_dir)
        (docs / "spec.docx").write_bytes(b"document")
        parsed = crawler._compute_docs_fingerprint()
        (docs / "spec_img_1.png").write_bytes(b"embedded image")
        (docs / "requirement_understanding_20260102_030405.txt").touch()
        (docs / "other.tmp").touch()
        self.assertEqual(crawler._compute_docs_fingerprint(), parsed)
        (docs / "other_img_1.png").write_bytes(b"user reference")
        self.assertNotEqual(crawler._compute_docs_fingerprint(), parsed)

    def test_reparse_clears_feedback_and_retains_id_history(self):
        crawler = SmartImageCrawler()
        crawler.keyword_mapping = {"cats": ["old.jpg"]}
        crawler._current_keywords = ["cats"]
        crawler.category_downloaded_ids = {"cats": {"old"}}
        crawler._save_progress()
        crawler._invalidate_stale_task_state()
        crawler.categories = {"dogs": ["pups"]}
        crawler.keyword_manager.set_categories(crawler.categories)
        folder = Path(CONFIG.output_dir) / "dogs"
        folder.mkdir()
        (folder / "new.jpg").touch()
        crawler._init_category_counts()
        crawler._scan_existing_images()
        self.assertEqual(crawler.keyword_mapping, {})
        self.assertEqual(crawler.progress_manager.category_download_counts["dogs"]["total"], 1)
        self.assertEqual(crawler.global_downloaded_ids, {"old", "new"})
        crawler._save_progress()
        resumed = SmartImageCrawler()
        self.assertTrue(resumed._load_progress())
        self.assertEqual(resumed.category_downloaded_ids["cats"], {"old"})

    def test_no_implicit_aliases_from_substrings_or_keywords(self):
        crawler = SmartImageCrawler()
        (Path(CONFIG.output_dir) / "熊猫").mkdir()
        crawler.categories = {"猫": ["kitten"], "熊猫": ["panda"], "动物": ["熊猫"]}
        crawler.keyword_manager.set_categories(crawler.categories)
        crawler._reconcile_categories_with_dirs()
        self.assertEqual(set(crawler.categories), {"猫", "熊猫", "动物"})
        self.assertEqual(crawler.keyword_manager.keyword_to_category["kitten"], "猫")

    def test_resume_matches_case_before_counting_and_ignores_quarantine(self):
        crawler = SmartImageCrawler()
        crawler.categories = {"Cats": ["kitten"]}
        crawler.keyword_manager.set_categories(crawler.categories)
        crawler._init_category_counts()
        crawler.progress_manager.target_overrides["Cats"] = 7
        crawler.progress_manager.paused_review_categories.add("Cats")
        crawler._save_progress()
        root = Path(CONFIG.output_dir)
        (root / "cats").mkdir()
        picture = root / "cats" / "keep.jpg"
        picture.touch()
        (root / ".quarantine").mkdir()
        (root / ".quarantine" / "other.jpg").touch()
        resumed = SmartImageCrawler()
        self.assertTrue(resumed._load_progress())
        pm = resumed.progress_manager
        self.assertEqual(pm.category_download_counts["cats"]["total"], 1)
        self.assertEqual(pm.target_overrides, {"cats": 7})
        self.assertEqual(pm.paused_review_categories, {"cats"})
        self.assertEqual(resumed.global_downloaded_ids, {"keep"})
        picture.rename(root / ".quarantine" / "keep.jpg")
        resumed._recalibrate_counts_after_deletion()
        self.assertEqual(pm.category_download_counts["cats"]["total"], 0)
        self.assertEqual(resumed.global_downloaded_ids, {"keep"})

    def test_task_without_criteria_does_not_inherit_old_standard(self):
        c = SmartImageCrawler()
        c.evaluator.set_requirement_criteria("previous task")
        c._invalidate_stale_task_state()
        c.progress_manager.requirement_fingerprint = c._compute_docs_fingerprint()
        c._save_progress()
        resumed = SmartImageCrawler()
        self.assertTrue(resumed._load_progress())
        self.assertEqual(resumed.evaluator.requirement_criteria, "")
