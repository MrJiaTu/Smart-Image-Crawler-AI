"""Isolated, offline fixtures for the crawler."""

from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from config import CONFIG, LLM_CONFIG, PIXEL_CONFIG, UNSPLASH_CONFIG
from storage import reset_storage


class CrawlerTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        for settings in (CONFIG, LLM_CONFIG, PIXEL_CONFIG, UNSPLASH_CONFIG):
            self.enterContext(patch.dict(vars(settings), vars(type(settings)())))
        CONFIG.enable_web_ui = False
        CONFIG.iteration_pause_seconds = 0
        reset_storage()
        self.addCleanup(reset_storage)
        self.enterContext(patch("socket.socket.connect",
                                side_effect=AssertionError("Unexpected network connection")))
