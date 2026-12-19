"""Start the real controller with local fixtures at the provider boundaries."""

import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from docx import Document
from PIL import Image
from requests import Response

from tests.support import CrawlerTestCase
from config import CONFIG, PIXEL_CONFIG
from llm_client import ImageEvaluator
from main_controller import SmartImageCrawler
from pexels_downloader import PexelsDownloader
from storage import reset_storage


class WorkflowTests(CrawlerTestCase):
    def setUp(self):
        super().setUp()
        CONFIG.sample_ratio = 1
        CONFIG.eval_max_concurrent = 1
        PIXEL_CONFIG.download_interval = 0
        PIXEL_CONFIG.api_key = "offline"
        folder = Path(CONFIG.docs_dir)
        folder.mkdir()
        doc = Document()
        doc.add_paragraph("需要三张日落图片")
        doc.save(folder / "request.docx")
        self.output = Path(CONFIG.output_dir)
        self.output.mkdir()
        self.searches = []
        self.pixel_data = BytesIO()
        Image.new("RGB", (32, 32)).save(self.pixel_data, "JPEG")

    def search(self, query, page, per_page, **kwargs):
        self.searches.append(query)
        return {"photos": [{"id": i, "src": {"original": str(i)}} for i in range(1, 9)],
                "total_results": 8}

    def image(self, url, **kwargs):
        result = Response()
        result.status_code = 200
        result._content = self.pixel_data.getvalue()
        result._content_consumed = True
        return result

    def run_task(self):
        crawler = SmartImageCrawler()
        downloader = PexelsDownloader()
        self.addCleanup(downloader.close)
        crawler.downloader.downloaders["pexels"] = downloader
        text = Mock()
        text.generate_text.return_value = json.dumps({
            "categories": {"sunsets": ["sunset"]}, "requirements": {"total_images": 3},
            "requirement_description": "温暖的色调",
        })
        vision = Mock()
        vision.chat_completion_with_image.side_effect = [
            json.dumps({"overall_score": score}) for score in (2, 9, 9, 10)
        ]
        crawler.evaluator._evaluator = ImageEvaluator(vision)
        def expand(*args, **kwargs):
            # Expansion before refill is useful, after completion it wastes quota.
            self.assertGreater(crawler.progress_manager.remaining_for("sunsets"), 0)
            return ["sunset"]

        with patch.object(crawler.document_parser, "_get_parser_client", return_value=text), \
                patch("builtins.input", return_value="skip"), \
                patch.object(downloader, "search_photos", self.search), \
                patch.object(downloader.session, "get", self.image), \
                patch.object(crawler.feedback_loop, "generate_optimized_keywords",
                             side_effect=expand), \
                self.assertLogs("main_controller", level="INFO") as log:
            crawler.run()
        self.assertFalse(any(r.levelname == "ERROR" for r in log.records), log.output)
        self.assertIn("需要三张日落图片", text.generate_text.call_args.args[0])
        self.assertTrue((self.output / "final_report.txt").exists())
        self.assertEqual(len(list((self.output / ".quarantine").rglob("*.jpg"))), 1)
        self.assertEqual(crawler.evaluator.get_low_quality_images_count(), 0)
        self.assertFalse(any("- Target: 100\n" in line for line in log.output))
        return crawler

    def test_json_quarantine_refill_and_resume(self):
        self.check_refill()

    def test_sqlite_quarantine_refill_and_resume(self):
        CONFIG.storage_backend = "sqlite"
        self.check_refill()

    def check_refill(self):
        c = self.run_task()
        self.assertEqual(len(c.evaluator.get_downloaded_images()), 3)
        self.assertEqual(len(self.searches), 2)
        reset_storage()
        resumed = SmartImageCrawler()
        with patch.object(resumed, "_parse_documents") as parse, \
                patch.object(resumed, "_execute_download_iteration") as download:
            resumed.resume()
        parse.assert_not_called()
        download.assert_not_called()
        self.assertEqual(len(resumed.global_downloaded_ids), 4)
        self.assertEqual(len(resumed.evaluator.evaluations), 4)
        self.assertEqual(resumed.evaluator.requirement_criteria, "温暖的色调")
        self.assertEqual(resumed.knowledge_base.keywords["sunset"].average_score, 7.5)

    def test_final_cleanup_recounts_even_when_budget_exhausted(self):
        CONFIG.max_iterations = 1
        c = self.run_task()
        self.assertEqual(c.progress_manager.category_download_counts["sunsets"]["total"], 2)
        self.assertIn("- Total images: 2\n", (self.output / "final_report.txt").read_text())
