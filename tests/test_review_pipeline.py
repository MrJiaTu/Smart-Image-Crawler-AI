import os
from pathlib import Path
from unittest.mock import patch

from config import CONFIG, load_config_from_env
from main_controller import SmartImageCrawler
from tests.support import CrawlerTestCase


class ReviewPipelineTests(CrawlerTestCase):
    def test_cleanup_settings_are_explicit(self):
        with patch.dict(os.environ, {"AUTO_DELETE": "true", "ENABLE_QUARANTINE": "false",
                                     "EVAL_MAX_RETRIES": "4"}):
            load_config_from_env()
        self.assertTrue(getattr(CONFIG, "auto_delete", False))
        self.assertFalse(CONFIG.enable_quarantine)
        self.assertEqual(CONFIG.eval_max_retries, 4)

    def test_full_review_retries_failed_and_ignores_quarantine(self):
        c = SmartImageCrawler()
        CONFIG.enable_full_review = True
        c.review_scope = "all"
        root = Path(CONFIG.output_dir)
        photo = root / "one.jpg"
        photo.touch()
        c.evaluator.evaluations[photo.name] = {"status": "failed", "evaluation": {}}
        quarantined = root / ".quarantine" / "two.jpg"
        quarantined.parent.mkdir(exist_ok=True)
        quarantined.touch()
        with patch.object(c.evaluator, "evaluate_sample", return_value={}) as review:
            c._execute_quality_evaluation([])
            self.assertEqual(review.call_args.args[0], [photo])
        self.assertEqual(c.downloader.get_total_downloaded(), 1)

    def test_rebuild_queue_retains_history_and_excludes_failed_results(self):
        c = SmartImageCrawler()
        photo = Path(CONFIG.output_dir) / "one.jpg"
        photo.touch()
        c.evaluator.evaluations = {
            photo.name: {"status": "failed", "file_path": str(photo), "evaluation": {}},
            "two.jpg": {"disposition": "deleted", "file_path": "gone.jpg",
                        "evaluation": {"overall_score": 2}},
        }
        c._sync_pending_queue_from_evaluations()
        self.assertEqual(c.review_orchestrator.pending_review_images, [])
        self.assertIn("two.jpg", c.evaluator.evaluations)

    def test_sampling_skips_valid_or_kept_images_before_selecting(self):
        c = SmartImageCrawler()
        root = Path(CONFIG.output_dir)
        kept, fresh = root / "kept.jpg", root / "fresh.jpg"
        kept.touch()
        fresh.touch()
        c.evaluator.evaluations[kept.name] = {
            "evaluation": {"overall_score": 2}, "disposition": "kept",
        }
        CONFIG.sample_ratio = 1
        with patch.object(c.evaluator, "evaluate_sample", return_value={}) as review:
            c._execute_quality_evaluation([str(kept), str(fresh)])
        self.assertEqual(review.call_args.args[0], [fresh])
