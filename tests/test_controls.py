from threading import Event, Thread
from unittest.mock import patch

from tests.support import CrawlerTestCase
from main_controller import SmartImageCrawler
from live_directive import parse_directive
from live_console import LiveConsole


class ControlTests(CrawlerTestCase):
    def setUp(self):
        super().setUp()
        self.c = SmartImageCrawler()
        self.c.categories = {"snow": ["snow"]}
        self.c._init_category_counts()
        self.c.keyword_manager.set_categories(self.c.categories)

    def test_plain_commands_do_not_require_model(self):
        with patch("live_directive.model_router.route_text", return_value=[]) as route:
            for message, expected in [("暂停", "pause"), ("恢复", "resume"),
                                      ("停止", "stop"), ("STOP", "stop"),
                                      ("pause", "pause"), ("resume", "resume")]:
                with self.subTest(message=message):
                    self.assertEqual(parse_directive(message, {})["actions"],
                                     [{"type": expected}])
            route.assert_not_called()

    def test_unparsed_command_preserves_criteria(self):
        self.c.evaluator.set_requirement_criteria("black and white")
        with patch("live_directive.model_router.route_text", return_value=[]):
            self.c.live_channel.submit("调整任务")
            self.c._apply_live_instructions()
        self.assertEqual(self.c.evaluator.requirement_criteria, "black and white")

    def test_stop_exits_outer_loop_without_refill(self):
        self.c._stop_requested = True
        with patch.object(self.c, "_check_continue_after_deletion",
                          side_effect=[True, False]) as refill:
            self.c._run_iteration_loop(["snow"])
        refill.assert_not_called()

    def test_stop_before_work_no_iteration_or_model_calls(self):
        self.c.live_channel.submit("停止")
        with patch("live_directive.model_router.route_text", return_value=[]), \
                patch.object(self.c, "_execute_download_iteration",
                             side_effect=AssertionError("started a new batch")):
            self.c._run_iteration_loop(["snow"])
        self.assertTrue(self.c._stop_requested)
        self.assertEqual(self.c.current_iteration, 0)

    def test_paused_consumer_handles_resume_and_stop_from_console(self):
        client = LiveConsole(self.c.live_channel, lambda: self.c).app.test_client()
        self.c.directive_applier.apply([{"type": "pause"}])
        reached_download = Event()

        def download(keywords):
            reached_download.set()
            self.c._stop_requested = True
            return 0, []

        with patch.object(self.c, "_execute_download_iteration", side_effect=download), \
                patch.object(self.c, "_execute_feedback_cycle") as feedback:
            for command in ("恢复", "停止"):
                with self.subTest(command=command):
                    self.c._stop_requested = False
                    self.c._pause_event.clear()
                    self.c.current_iteration = 0
                    reached_download.clear()
                    errors = []

                    def run():
                        try:
                            self.c._run_download_loop(["snow"])
                        except Exception as exc:
                            errors.append(exc)

                    worker = Thread(target=run, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(client.post("/api/chat", json={"message": command}).json["success"])
                        worker.join(2)
                        self.assertFalse(worker.is_alive(), "paused worker ignored command")
                        self.assertFalse(errors)
                        self.assertEqual(reached_download.is_set(), command == "恢复")
                        feedback.assert_not_called()
                    finally:
                        self.c._stop_requested = True
                        self.c._pause_event.set()
                        worker.join(2)

    def test_console_bind_failure_does_not_leave_phantom_review_channel(self):
        from config import CONFIG
        CONFIG.enable_web_ui = True
        with patch("werkzeug.serving.make_server", side_effect=SystemExit(1)), \
                patch("flask.Flask.run"):
            crawler = SmartImageCrawler()
        self.assertIsNone(crawler.live_console)

    def test_stop_during_understanding_review_keeps_existing_checkpoint(self):
        from pathlib import Path
        from storage import get_storage
        report = Path("review.txt")
        report.touch()
        c = self.c
        c.document_parser.last_report_path = report
        c.live_console = object()
        c.live_channel.submit("停止")
        parsed = {"categories": {"next": ["next"]}}
        with patch.object(c.document_parser, "parse_all_documents", return_value=parsed), \
                patch("builtins.input", side_effect=EOFError):
            worker = Thread(target=c._parse_documents, daemon=True)
            worker.start()
            try:
                worker.join(1.5)
                self.assertFalse(worker.is_alive())
                self.assertTrue(c._stop_requested)
                self.assertIsNone(get_storage().load_document("crawler_progress"))
            finally:
                c.submit_understanding_review("skip")
                worker.join(2)

    def test_missing_platform_does_not_spend_iterations_on_keyword_expansion(self):
        from config import CONFIG
        CONFIG.max_iterations = 1
        with patch.object(self.c, "_parse_documents", return_value=["snow"]), \
                patch.object(self.c, "_execute_feedback_cycle", return_value={}) as feedback, \
                patch.object(self.c, "_generate_keywords_for_under_target") as generate:
            result = self.c.run()
        feedback.assert_not_called()
        generate.assert_not_called()
        self.assertEqual(self.c.current_iteration, 0)
        self.assertIs(result, False)
