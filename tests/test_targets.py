import json
from pathlib import Path
from unittest.mock import Mock, patch

from tests.support import CrawlerTestCase
from config import CONFIG
from main_controller import SmartImageCrawler, main
from storage import get_storage


class TargetTests(CrawlerTestCase):
    def parse(self, requirements, **cli):
        c = SmartImageCrawler(cli)
        result = {"categories": {"猫": ["cat"], "狗": ["dog"]}, "requirements": requirements}
        with patch.object(c.document_parser, "parse_all_documents", return_value=result):
            self.assertEqual(c._parse_documents(), ["cat", "dog"])
        return c

    def test_document_total_and_remainder_persist(self):
        c = self.parse({"total_images": 5})
        self.assertEqual(c.progress_manager._target_of("猫"), 3)
        self.assertEqual(c.progress_manager._target_of("狗"), 2)
        resumed = SmartImageCrawler()
        self.assertTrue(resumed._load_progress())
        self.assertFalse(resumed._detect_requirement_change())
        self.assertEqual(resumed.progress_manager._target_of("狗"), 2)

    def test_cli_overrides_document_even_after_resume(self):
        self.parse({"total_images": 5, "per_category": 3}, total_images=2)
        same_task = SmartImageCrawler()
        self.assertTrue(same_task._load_progress())
        self.assertEqual(same_task.progress_manager.total_target, 2)
        resumed = SmartImageCrawler({"total_images": 1})
        self.assertTrue(resumed._load_progress())
        self.assertEqual(resumed.progress_manager._target_of("猫"), 1)
        self.assertEqual(resumed.progress_manager._target_of("狗"), 0)

    def test_explicit_per_category_and_default(self):
        self.assertEqual(self.parse({}).progress_manager._target_of("狗"), 50)
        self.assertEqual(self.parse({"per_category": 4}).progress_manager._target_of("狗"), 4)

    def test_invalid_document_does_not_replace_old_task(self):
        old = self.parse({"total_images": 3})
        old.knowledge_base.add_keyword("kitten")
        source = Path(CONFIG.docs_dir) / "new.txt"
        source.write_text("水果")
        for reply in ("bad json", json.dumps({"categories": {"水果": ["pear"]},
                                              "requirements": {"total_images": -2}})):
            with self.subTest(reply=reply):
                c = SmartImageCrawler()
                client = Mock()
                client.generate_text.return_value = reply
                with patch.object(c.document_parser, "_get_parser_client", return_value=client), \
                        patch.object(c, "_run_iteration_loop") as download, \
                        patch("builtins.input", return_value="skip"):
                    c.run()
                download.assert_not_called()
                self.assertIn("kitten", get_storage().load_document("keywords", {}))
                self.assertIn("猫", get_storage().load_document("crawler_progress")["categories"])

    def test_legacy_json_ids(self):
        get_storage().save_document("crawler_progress", {
            "category_downloaded_ids": {"猫": {"ids": [12, "abc"]}},
        })
        c = SmartImageCrawler()
        self.assertTrue(c._load_progress())
        self.assertEqual(c.global_downloaded_ids, {"12", "abc"})

    def test_does_not_spin_if_every_category_has_explicit_smaller_target(self):
        c = self.parse({})
        pm = c.progress_manager
        pm.target_overrides = {"猫": 1, "狗": 1}
        for category in pm.category_download_counts:
            pm.update_category_count(category, "kw", 1)
        self.assertFalse(pm.should_continue_by_category()[0])

    def test_all_keywords_assigned_and_limited_to_remaining_gap(self):
        c = self.parse({"total_images": 5})
        c.progress_manager.update_category_count("猫", "cat", 2)
        c.keyword_manager.keyword_to_category["kitty"] = "猫"
        with patch("main_controller.get_enabled_platforms", return_value=["pexels", "unsplash"]), \
                patch.object(c.downloader, "get_downloader") as get:
            download = get.return_value.download_batch
            download.return_value = (0, [], 0, 0)
            c._execute_download_iteration(["cat", "dog", "kitty"])
            self.assertCountEqual([call.args for call in download.call_args_list],
                                  [("cat", 1), ("kitty", 1), ("dog", 2)])

    def test_existing_surplus_counts_toward_explicit_total(self):
        c = self.parse({"total_images": 5})
        pm = c.progress_manager
        pm.update_category_count("猫", "cat", 4)
        with patch("main_controller.get_enabled_platforms", return_value=["pexels"]), \
                patch.object(c.downloader, "get_downloader") as get:
            download = get.return_value.download_batch
            download.return_value = (0, [], 0, 0)
            c._execute_download_iteration(["dog"])
            self.assertEqual(download.call_args.args, ("dog", 1))
        pm.update_category_count("狗", "dog", 1)
        self.assertFalse(pm.should_continue_by_category()[0])

    def test_batch_size_cli(self):
        with patch("sys.argv", ["main.py", "--batch-size", "2"]), \
                patch.object(SmartImageCrawler, "run"):
            main()
        self.assertEqual(CONFIG.images_per_keyword, 2)

    def test_invalid_cli_limits(self):
        for option in ("--batch-size", "--total-images"):
            with self.subTest(option=option), patch("sys.argv", ["main.py", option, "0"]), \
                    patch.object(SmartImageCrawler, "run"), self.assertRaises(SystemExit) as exc:
                main()
            self.assertEqual(exc.exception.code, 2)

    def test_invalid_human_edit_cannot_start_original_download(self):
        c = SmartImageCrawler()
        report = Path("understanding.txt")
        report.write_text("broken edit")
        c.document_parser.last_report_path = report
        raw = {"categories": {"fruit": ["pear"]}, "requirements": {"total_images": 500}}
        with patch.object(c.document_parser, "parse_all_documents", return_value=raw), \
                patch("builtins.input", return_value=""):
            self.assertEqual(c._parse_documents(), [])
        self.assertIsNone(get_storage().load_document("crawler_progress"))

    def test_override_cannot_create_an_unreachable_category(self):
        c = self.parse({"total_images": 5})
        c.directive_applier.apply([{"type": "set_target", "category": "unknown", "count": 5}])
        self.assertNotIn("unknown", c.progress_manager.category_download_counts)
        self.assertEqual(c.progress_manager.remaining_for("猫"), 3)
