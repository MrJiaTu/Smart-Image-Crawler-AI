"""Offline regression tests for evaluation, review and keyword feedback."""

from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from config import CONFIG
from feedback_loop import FeedbackLoop
from image_evaluator import ImageQualityEvaluator
from knowledge_base import KnowledgeBase, MemoryBase
from llm_client import ImageEvaluator
from tests.support import CrawlerTestCase
from web_reviewer import WebReviewer


class QualityTests(CrawlerTestCase):
    def setUp(self):
        super().setUp()
        CONFIG.eval_max_concurrent = 1
        self.enterContext(patch("llm_client.time.sleep"))
        CONFIG.min_quality_score = 6
        self.evaluator = ImageQualityEvaluator()
        self.photo = self.evaluator.output_dir / "sea" / "123.jpg"
        self.photo.parent.mkdir()
        Image.new("RGB", (32, 32)).save(self.photo)
        self.client = Mock()
        self.evaluator._evaluator = ImageEvaluator(self.client)

    def evaluate(self, reply):
        self.client.chat_completion_with_image.return_value = reply
        return self.evaluator.evaluate_sample([self.photo])[self.photo.name]

    def feedback(self, files):
        feedback = FeedbackLoop(KnowledgeBase(), MemoryBase(), self.evaluator)
        result = feedback.evaluate_and_update({"sea": files})
        return result["effectiveness"]["sea"]

    def test_timeout_does_not_delete_or_poison_feedback_and_can_retry(self):
        CONFIG.auto_delete = True
        self.client.chat_completion_with_image.side_effect = TimeoutError()
        record = self.evaluate(None)
        self.assertEqual(self.evaluator.batch_review_low_quality(), (0, []))
        self.assertTrue(self.photo.exists())
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("overall_score", record["evaluation"])
        self.assertEqual(self.feedback([self.photo.name])["effectiveness"], "unknown")
        self.client.chat_completion_with_image.side_effect = None
        self.evaluate('{"overall_score": 9}')
        self.assertEqual(self.feedback([self.photo.name])["average_score"], 9)

    def test_invalid_model_result_is_not_a_score(self):
        CONFIG.eval_max_concurrent = 2
        CONFIG.eval_max_retries = 0
        for response in ("bad JSON", '{}', '{"overall_score": "NaN"}',
                         '{"overall_score": false}', '{"overall_score": -1}'):
            with self.subTest(response=response):
                record = self.evaluate(response)
                self.assertEqual(record["status"], "failed")
                self.assertEqual(self.evaluator.get_low_quality_images_count(), 0)

    def test_no_vision_model_leaves_file_unscored(self):
        self.evaluator._evaluator = None
        with patch("image_evaluator.LLMClientFactory.get_evaluation_client",
                   side_effect=RuntimeError("no vision model")):
            record = self.evaluate(None)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(self.evaluator.get_low_quality_images(), [])

    def test_legacy_fallback_is_never_deleted(self):
        CONFIG.auto_delete = True
        for message in ("Vision evaluation failed: timeout",
                        "Cannot parse JSON response",
                        "Basic evaluation (file size heuristic)"):
            self.evaluator.evaluations[self.photo.name] = {
                "file_path": str(self.photo),
                "evaluation": {"overall_score": 5, "comments": message},
            }
            self.assertEqual(self.evaluator.batch_review_low_quality(), (0, []))
            self.assertEqual(self.feedback([self.photo.name])["evaluated_images"], 0)
            self.assertTrue(self.photo.exists())

    def test_quarantine_keeps_feedback_and_does_not_overwrite(self):
        target = self.evaluator.output_dir / ".quarantine" / "sea" / self.photo.name
        target.parent.mkdir(parents=True)
        target.write_bytes(b"earlier")
        record = self.evaluate('{"overall_score":2}')
        self.evaluator.evaluations["other.jpg"] = {"evaluation": {"overall_score": 8}}
        self.assertEqual(self.evaluator.batch_review_low_quality(), (1, []))
        self.assertFalse(self.photo.exists())
        self.assertEqual(target.read_bytes(), b"earlier")
        self.assertTrue(Path(record["quarantine_path"]).is_file())
        self.evaluator = ImageQualityEvaluator()
        self.assertEqual(self.evaluator.get_downloaded_images(), [])
        self.assertEqual(self.evaluator.batch_review_low_quality(), (0, []))
        result = self.feedback([self.photo.name, "other.jpg"])
        self.assertEqual(result["average_score"], 5)
        self.assertEqual(result["effectiveness"], "poor")

    def test_explicit_delete_keeps_zero_score(self):
        CONFIG.auto_delete = True
        self.evaluate('{"overall_score": 0}')
        self.assertEqual(self.evaluator.batch_review_low_quality(), (1, []))
        self.assertFalse(self.photo.exists())
        self.evaluator = ImageQualityEvaluator()
        self.assertEqual(self.feedback([self.photo.name])["effectiveness"], "poor")
        self.assertEqual(KnowledgeBase().get_keyword_effectiveness("sea"), "poor")

    def test_manual_review_preserves_kept_photo(self):
        CONFIG.auto_delete = False
        CONFIG.enable_quarantine = False
        self.evaluate('{"overall_score":2}')
        self.assertEqual(self.evaluator.batch_review_low_quality(), (0, []))
        reviewer = WebReviewer(self.evaluator)
        reviewer.images = self.evaluator.get_low_quality_images()
        client = reviewer.app.test_client()
        self.assertEqual(client.post("/api/submit", json={"to_delete": []}).status_code, 200)
        self.assertTrue(self.photo.exists())
        self.assertEqual(self.evaluator.get_low_quality_images_count(), 0)

    def test_stale_record_cannot_remove_replacement_or_outside_file(self):
        CONFIG.auto_delete = True
        self.evaluate('{"overall_score": 2}')
        self.photo.write_bytes(b"replaced")
        outside = Path("other.jpg")
        outside.write_bytes(b"outside output")
        self.evaluator.evaluations[outside.name] = {
            "file_path": str(outside), "evaluation": {"overall_score": 1},
        }
        self.evaluator.batch_review_low_quality()
        self.assertTrue(outside.exists())
        self.assertTrue(self.photo.exists())

    def test_manual_review_can_stop_or_fail_to_bind(self):
        CONFIG.enable_quarantine = False
        CONFIG.enable_web_ui = True
        self.evaluate('{"overall_score": 3}')
        self.evaluator.should_stop = Mock(side_effect=[False, True])
        with patch("werkzeug.serving.make_server") as make_server, patch(
            "web_reviewer.threading.Timer"
        ):
            self.assertEqual(self.evaluator.batch_review_low_quality(), (0, []))
            server = make_server.return_value.__enter__.return_value
            server.handle_request.assert_called_once()
        with patch("werkzeug.serving.make_server", side_effect=SystemExit(1)):
            removed, errors = self.evaluator.batch_review_low_quality()
        self.assertEqual(removed, 0)
        self.assertTrue(errors)
        self.assertTrue(self.photo.exists())

    def test_stop_scheduling_parallel_reviews_on_main_thread(self):
        from threading import get_ident
        caller = get_ident()
        CONFIG.eval_max_concurrent = 2
        self.client.chat_completion_with_image.return_value = '{"overall_score": 8}'
        calls = []
        def stop():
            calls.append(get_ident())
            return len(calls) > 1

        self.evaluator.should_stop = stop
        paths = [self.photo.with_name(f"{i}.jpg") for i in range(5)]
        for path in paths:
            path.write_bytes(self.photo.read_bytes())
        results = self.evaluator.evaluate_sample(paths)
        self.assertGreater(len(results), 0)
        self.assertLessEqual(len(results), 2)
        self.assertEqual(set(calls), {caller})

    def test_retry_invalid_reply_with_bounded_attempts(self):
        CONFIG.eval_max_retries = 1
        self.client.chat_completion_with_image.side_effect = [
            "bad JSON", '{"overall_score": 9}',
        ]
        result = self.evaluate(None)
        self.assertEqual(result["evaluation"]["overall_score"], 9)
        self.assertEqual(self.client.chat_completion_with_image.call_count, 2)

    def test_network_retry_budget_is_not_multiplied(self):
        import requests
        from llm_client import DoubaoClient
        CONFIG.eval_max_retries = 1
        client = DoubaoClient()
        self.evaluator._evaluator = ImageEvaluator(client)
        with patch.object(client, "is_available", return_value=True), patch.object(
            client, "_chat_completion_via_http", side_effect=requests.Timeout
        ) as request, patch("llm_client.time.sleep"):
            result = self.evaluate(None)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(request.call_count, 2)

    def test_recomputing_feedback_clears_automated_fallback_marks(self):
        knowledge = KnowledgeBase()
        knowledge.update_keyword_stats("sea", {"evaluated_images": 1, "average_score": 5})
        self.evaluator.evaluations[self.photo.name] = {
            "evaluation": {"overall_score": 5, "comments": "Cannot parse JSON response"}
        }
        self.feedback([self.photo.name])
        self.assertEqual(KnowledgeBase().get_keyword_effectiveness("sea"), "unknown")
        KnowledgeBase().mark_keyword_effectiveness("sea", "poor")
        self.feedback([self.photo.name])
        self.assertEqual(KnowledgeBase().get_keyword_effectiveness("sea"), "poor")

    def test_manual_review_only_removes_explicit_selection(self):
        CONFIG.auto_delete = False
        CONFIG.enable_quarantine = False
        self.evaluate('{"overall_score":2}')
        reviewer = WebReviewer(self.evaluator)
        reviewer.images = self.evaluator.get_low_quality_images()
        client = reviewer.app.test_client()
        self.assertEqual(client.post("/api/submit", json={"to_delete": [-1]}).status_code, 400)
        self.assertTrue(self.photo.exists())
        submission = client.post("/api/submit", json={"to_delete": [0]})
        self.assertEqual(submission.json["deleted_count"], 1)
        self.assertFalse(self.photo.exists())
        self.assertEqual(self.feedback([self.photo.name])["average_score"], 2)
