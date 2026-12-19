"""Deterministic interleaving tests, no platform traffic or latency benchmarks."""

from pathlib import Path
from threading import Event, get_ident
from unittest.mock import Mock, patch

from tests.support import CrawlerTestCase
from config import CONFIG, PIXEL_CONFIG, UNSPLASH_CONFIG
from main_controller import SmartImageCrawler
from storage import get_storage, reset_storage
from unsplash_downloader import UnsplashDownloader


class PipelineTests(CrawlerTestCase):
    def setUp(self):
        super().setUp()
        PIXEL_CONFIG.api_key = "offline"
        CONFIG.sample_ratio = 1
        CONFIG.eval_max_concurrent = 1
        CONFIG.review_queue_capacity = 2
        self.c = SmartImageCrawler()
        self.c.categories = {"land": ["hill", "lake", "field"]}
        self.c.keyword_manager.set_categories(self.c.categories)
        self.c._init_category_counts()
        self.c._current_keywords = self.c.categories["land"]
        self.c.progress_manager.requirement_fingerprint = self.c._compute_docs_fingerprint()
        self.root = Path(CONFIG.output_dir) / "land"
        self.root.mkdir()
        self.client = Mock()
        self.client.evaluate_image.return_value = {"overall_score": 8}
        self.c.evaluator._evaluator = self.client
        self.downloader = Mock()
        self.downloader.get_hourly_requests_remaining.return_value = 10
        self.c.downloader.downloaders["pexels"] = self.downloader
        self.downloader.download_batch.side_effect = self.download

    def download(self, keyword, budget, **kwargs):
        path = self.root / f"{keyword}.jpg"
        path.touch()
        return 1, [str(path)], 0, 1

    def test_download_overlaps_scoring_but_feedback_sees_final_results(self):
        started, second_batch = Event(), Event()
        overlap = []

        def score(path, **kwargs):
            if path.endswith("hill.jpg"):
                started.set()
                overlap.append(second_batch.wait(2))
            return {"overall_score": 8}

        def download(keyword, *args, **kwargs):
            if keyword == "lake":
                started.wait(2)
                second_batch.set()
            return self.download(keyword, *args, **kwargs)

        self.downloader.download_batch.side_effect = download
        self.client.evaluate_image.side_effect = score
        self.c._execute_download_iteration(["hill", "lake"])
        self.assertEqual(overlap, [True])
        results = get_storage().load_evaluations()
        self.assertEqual(set(results), {"hill.jpg", "lake.jpg"})
        self.assertEqual(results["lake.jpg"]["search_keyword"], "lake")
        self.assertEqual(results["hill.jpg"]["category"], "land")
        self.assertEqual(self.c.get_status_snapshot()["pending_samples"], 0)

    def test_backpressure_caps_outstanding_samples(self):
        CONFIG.review_queue_capacity = 1
        CONFIG.eval_max_concurrent = 4
        order = []
        self.client.evaluate_image.side_effect = lambda *a, **kw: (
            order.append("review") or {"overall_score": 7}
        )
        self.downloader.download_batch.side_effect = lambda *a, **kw: (
            order.append("download") or self.download(*a, **kw)
        )
        self.c._execute_download_iteration(["hill", "lake"])
        self.assertEqual(order, ["download", "review"] * 2)

    def test_stop_preserves_unscheduled_work_and_resume_drains_before_feedback(self):
        CONFIG.review_queue_capacity = 3
        done = Event()
        paths = [self.root / f"{i}.jpg" for i in range(3)]
        for path in paths:
            path.touch()
        self.downloader.download_batch.side_effect = None
        self.downloader.download_batch.return_value = (3, list(map(str, paths)), 0, 3)

        def score(*args, **kwargs):
            self.c.live_channel.submit("stop")
            done.set()
            return {"overall_score": 8}

        self.client.evaluate_image.side_effect = score
        self.c.progress_manager.total_override = 3
        self.c._execute_download_iteration(["hill"])
        self.assertTrue(done.is_set())
        self.assertTrue(self.c._stop_requested)
        self.assertEqual(len(self.c.evaluator.evaluations), 1)
        self.c._save_progress()
        reset_storage()
        resume = SmartImageCrawler()
        resume.evaluator._evaluator = Mock()
        resume.evaluator._evaluator.evaluate_image.return_value = {"overall_score": 9}
        self.assertTrue(resume.resume())
        self.assertEqual(resume.evaluator._evaluator.evaluate_image.call_count, 2)
        self.assertEqual(len(get_storage().load_evaluations()), 3)
        self.assertEqual(resume.get_status_snapshot()["pending_samples"], 0)
        self.assertEqual(resume.knowledge_base.keywords["hill"].evaluated_images, 3)

    def test_controller_writes_only_changed_sqlite_scores_on_main_thread(self):
        CONFIG.storage_backend = "sqlite"
        reset_storage()
        store = get_storage()
        store.save_evaluation("old.jpg", {"evaluation": {"overall_score": 10}})
        changes = []
        save = store.save_evaluation_batch

        def record(batch):
            changes.append((get_ident(), list(batch)))
            save(batch)

        self.client.evaluate_image.return_value = {"overall_score": 2}
        with patch.object(store, "save_evaluation_batch", side_effect=record):
            self.c._execute_download_iteration(["lake"])
            self.c._process_pending_reviews()
        self.assertEqual(changes, [(get_ident(), ["lake.jpg"])] * 2)
        records = store.load_evaluations()
        self.assertIn("old.jpg", records)
        self.assertEqual(records["lake.jpg"]["disposition"], "quarantined")

    def test_exhausted_platform_yields_to_other_platform(self):
        UNSPLASH_CONFIG.access_key = "offline"
        exhausted = Mock()
        exhausted.get_hourly_requests_remaining.return_value = 0
        exhausted.download_batch.return_value = (0, [], 0, 0)
        self.c.downloader.downloaders["unsplash"] = exhausted
        self.c._execute_download_iteration(["hill", "lake", "field"])
        exhausted.download_batch.assert_not_called()
        self.assertEqual(self.downloader.download_batch.call_count, 3)

    def test_stop_during_last_review_still_updates_feedback_on_resume(self):
        def score(*args, **kwargs):
            self.c.live_channel.submit("stop")
            return {"overall_score": 8}

        self.c.progress_manager.total_override = 1
        self.client.evaluate_image.side_effect = score
        self.c._execute_download_iteration(["hill"])
        self.c._save_progress()
        reset_storage()
        resumed = SmartImageCrawler()
        with patch.object(resumed, "_execute_download_iteration") as download:
            self.assertTrue(resumed.resume())
        download.assert_not_called()
        self.assertEqual(resumed.knowledge_base.keywords["hill"].evaluated_images, 1)

    def test_pause_review_category_applies_to_waiting_samples(self):
        release = Event()

        def score(*args, **kwargs):
            release.wait(2)
            return {"overall_score": 8}

        self.client.evaluate_image.side_effect = score
        paths = [self.root / f"{i}.jpg" for i in range(2)]
        for path in paths:
            path.touch()
        with self.c._review_pipeline() as reviews:
            reviews.enqueue(paths, "lake", "land")
            self.c.progress_manager.paused_review_categories.add("land")
            release.set()
        self.assertEqual(self.client.evaluate_image.call_count, 1)
        self.assertEqual(set(self.c.evaluator.evaluations), {"0.jpg"})

    def test_unavailable_vision_provider_is_probed_once_per_iteration(self):
        self.c.evaluator._evaluator = None
        with patch("image_evaluator.LLMClientFactory.get_evaluation_client",
                   side_effect=RuntimeError("offline")) as probe:
            self.c._execute_download_iteration(["hill", "lake", "field"])
        probe.assert_called_once()
        self.assertEqual(len(self.c.evaluator.evaluations), 3)
        self.assertTrue(all(r["status"] == "failed" for r in self.c.evaluator.evaluations.values()))
        self.assertFalse(self.c.review_orchestrator.pending_review_images)

    def test_restore_skips_stale_invalid_and_already_scored_entries(self):
        for filename in ("ok.jpg", "scored.jpg", "notes.txt", ".hidden.jpg"):
            (self.root / filename).touch()
        self.c.progress_manager.pending_samples = {
            name: ("land", "lake") for name in (
                "ok.jpg", "scored.jpg", "gone.jpg", "notes.txt", ".hidden.jpg",
                "../land/ok.jpg",
            )
        }
        self.c.evaluator.evaluations["scored.jpg"] = {"evaluation": {"overall_score": 8}}
        with self.c._review_pipeline() as reviews:
            reviews.restore()
        self.client.evaluate_image.assert_called_once()
        self.assertFalse(self.c.progress_manager.pending_samples)
        self.assertEqual(set(self.c.evaluator.evaluations), {"ok.jpg", "scored.jpg"})

    def test_checkpoint_remaps_category_case_and_drops_samples_on_new_task(self):
        self.c.progress_manager.pending_samples = {"hill.jpg": ("land", "hill")}
        self.c._save_progress()
        self.root.rename(self.root.with_name("Land"))
        resumed = SmartImageCrawler()
        self.assertTrue(resumed._load_progress())
        self.assertEqual(resumed.progress_manager.pending_samples, {"hill.jpg": ("Land", "hill")})
        resumed._invalidate_stale_task_state()
        self.assertFalse(resumed.progress_manager.pending_samples)

    def test_full_review_for_another_category_keeps_the_current_sample(self):
        other = self.root.parent / "sea"
        other.mkdir()
        (other / "water.jpg").touch()
        CONFIG.enable_full_review = True
        self.c.review_scope = "all"
        self.c.review_category = "sea"
        self.c._execute_download_iteration(["hill"])
        self.assertEqual(set(self.c.evaluator.evaluations), {"hill.jpg", "water.jpg"})
        self.assertEqual(self.client.evaluate_image.call_count, 2)
        self.assertEqual(self.c.review_scope, "sample")

    def test_full_review_of_active_category_does_not_double_score(self):
        CONFIG.enable_full_review = True
        self.c.review_scope = "all"
        self.c._execute_download_iteration(["hill"])
        self.assertEqual(set(self.c.evaluator.evaluations), {"hill.jpg"})
        self.client.evaluate_image.assert_called_once()

    def test_ready_provider_preferred_while_other_is_pacing(self):
        UNSPLASH_CONFIG.access_key = "offline"
        pacing = UnsplashDownloader()
        self.addCleanup(pacing.close)
        pacing._reserve_search()
        self.assertGreater(pacing.get_hourly_requests_remaining(), 0)
        self.c.downloader.downloaders["unsplash"] = pacing
        with patch.object(pacing, "download_batch", return_value=(0, [], 0, 0)) as unavailable:
            self.c._execute_download_iteration(["hill"])
        unavailable.assert_not_called()
        self.downloader.download_batch.assert_called_once()
