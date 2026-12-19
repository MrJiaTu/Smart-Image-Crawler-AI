"""Exercise the search scheduler with an advancing clock and no HTTP traffic."""

from email.utils import formatdate
from unittest.mock import patch

from requests import Response

from config import PIXEL_CONFIG, UNSPLASH_CONFIG
from pexels_downloader import PexelsDownloader
from tests.support import CrawlerTestCase
from unsplash_downloader import UnsplashDownloader


def reply(status, **headers):
    result = Response()
    result.status_code = status
    result.headers.update(headers)
    result._content = b"{}"
    return result


class QuotaTests(CrawlerTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1_700_000_000.0
        self.enterContext(patch("time.time", side_effect=lambda: self.now))
        self.enterContext(patch("time.sleep", side_effect=self.advance))
        PIXEL_CONFIG.api_key = "local"
        PIXEL_CONFIG.request_interval = 0
        UNSPLASH_CONFIG.access_keys = ["first", "second"]
        UNSPLASH_CONFIG.max_requests_per_hour = 3600
        UNSPLASH_CONFIG.request_interval = 0

    def advance(self, seconds):
        self.now += seconds

    def downloader(self, cls, *responses):
        dl = cls()
        self.addCleanup(dl.close)
        self.calls = []

        def get(url, **kwargs):
            headers = kwargs.get("headers", dl.session.headers)
            self.calls.append((headers.get("Authorization"), self.now))
            return responses[len(self.calls) - 1]

        self.enterContext(patch.object(dl.session, "get", side_effect=get))
        return dl

    def test_unique_keys_rotate_and_consume_only_real_attempts(self):
        UNSPLASH_CONFIG.access_keys += ["first", " "]
        dl = self.downloader(UnsplashDownloader, reply(200), reply(200), reply(200))
        self.assertEqual(dl.get_hourly_requests_remaining(), 7200)
        for _ in range(3):
            dl.search_photos("test", 1, 10)
        self.assertEqual([h for h, _ in self.calls], [
            "Client-ID first", "Client-ID second", "Client-ID first",
        ])
        self.assertEqual(dl.get_hourly_requests_remaining(), 7197)

    def test_cooled_key_is_excluded_from_rotation_and_quota(self):
        for status in (403, 429):
            with self.subTest(status=status):
                dl = self.downloader(UnsplashDownloader,
                                     reply(status, **{"Retry-After": "90"}),
                                     reply(200), reply(200))
                dl.search_photos("test", 1, 10)
                dl.search_photos("test", 1, 10)
                self.assertEqual([h for h, _ in self.calls], [
                    "Client-ID first", "Client-ID second", "Client-ID second",
                ])
                self.assertEqual(dl.get_hourly_requests_remaining(), 3598)
                self.advance(90)
                self.assertEqual(dl.get_hourly_requests_remaining(), 7197)

    def test_an_unused_key_is_not_throttled_by_another_keys_hourly_budget(self):
        UNSPLASH_CONFIG.max_requests_per_hour = 1
        dl = self.downloader(UnsplashDownloader, reply(200), reply(200))
        dl.search_photos("test", 1, 10)
        self.assertEqual(dl.get_hourly_requests_remaining(), 1)
        dl.search_photos("test", 1, 10)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        with self.assertRaises(RuntimeError):
            dl.search_photos("test", 1, 10)
        self.assertEqual(len(self.calls), 2)

    def test_missing_keys_do_not_advertise_quota_or_send_requests(self):
        PIXEL_CONFIG.api_key = ""
        UNSPLASH_CONFIG.access_keys = []
        for cls in (PexelsDownloader, UnsplashDownloader):
            with self.subTest(cls=cls):
                dl = self.downloader(cls)
                self.assertEqual(dl.get_hourly_requests_remaining(), 0)
                with self.assertRaises(RuntimeError):
                    dl.search_photos("test", 1, 10)
                self.assertFalse(self.calls)

    def test_retry_after_seconds_http_date_and_malformed_header(self):
        for header, delay in ((formatdate(self.now + 20, usegmt=True), 20),
                              ("9", 9), ("bad", 60)):
            with self.subTest(header=header):
                dl = self.downloader(PexelsDownloader,
                                     reply(429, **{"Retry-After": header}), reply(200))
                start = self.now
                dl.search_photos("test", 1, 10)
                self.assertEqual(self.now - start, delay)
                self.assertEqual(dl.get_hourly_requests_remaining(),
                                 PIXEL_CONFIG.max_requests_per_hour - 2)

    def test_bounded_retries_keep_last_cooldown(self):
        for cls in (PexelsDownloader, UnsplashDownloader):
            with self.subTest(cls=cls):
                UNSPLASH_CONFIG.access_keys = ["first"]
                dl = self.downloader(cls, *[reply(429, **{"Retry-After": "2"})] * 3)
                with self.assertRaises(RuntimeError):
                    dl.search_photos("test", 1, 10)
                self.assertEqual(len(self.calls), 3)
                self.assertEqual(dl.get_hourly_requests_remaining(), 0)

    def test_long_retry_after_defers_without_retrying_early(self):
        dl = self.downloader(PexelsDownloader, reply(429, **{"Retry-After": "7200"}))
        start = self.now
        with self.assertRaises(RuntimeError):
            dl.search_photos("test", 1, 10)
        self.assertEqual(self.now, start)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(7199)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(1)
        self.assertEqual(dl.get_hourly_requests_remaining(), dl.max_requests_per_hour)

    def test_permission_denial_is_not_a_rate_limit(self):
        dl = self.downloader(UnsplashDownloader, reply(403))
        with self.assertRaises(RuntimeError):
            dl.search_photos("test", 1, 10)
        self.assertEqual(len(self.calls), 1)

    def test_remaining_is_read_only_and_uses_sliding_window(self):
        PIXEL_CONFIG.max_requests_per_hour = 2
        dl = self.downloader(PexelsDownloader, reply(200), reply(200), reply(200))
        dl.search_photos("test", 1, 10)
        self.advance(5)
        dl.search_photos("test", 1, 10)
        self.advance(3594)
        for _ in range(3):
            self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(1)
        self.assertEqual(dl.get_hourly_requests_remaining(), 1)
        dl.search_photos("test", 1, 10)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(5)
        self.assertEqual(dl.get_hourly_requests_remaining(), 1)

    def test_server_remaining_and_reset_override_local_capacity(self):
        dl = self.downloader(PexelsDownloader, reply(200, **{
            "X-Ratelimit-Remaining": "1", "X-Ratelimit-Reset": str(int(self.now + 300)),
        }), reply(200))
        dl.search_photos("test", 1, 10)
        self.assertEqual(dl.get_hourly_requests_remaining(), 1)
        dl.search_photos("test", 1, 10)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(300)
        self.assertEqual(dl.get_hourly_requests_remaining(), dl.max_requests_per_hour - 2)

    def test_remaining_without_reset_keeps_unexpired_window(self):
        dl = self.downloader(PexelsDownloader, reply(200, **{
            "X-Ratelimit-Remaining": "1", "X-Ratelimit-Reset": str(int(self.now + 300)),
        }), reply(200, **{"X-Ratelimit-Remaining": "0"}))
        dl.search_photos("test", 1, 10)
        self.advance(10)
        dl.search_photos("test", 1, 10)
        self.advance(289)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(1)
        self.assertEqual(dl.get_hourly_requests_remaining(), dl.max_requests_per_hour - 2)

    def test_regular_pacing_can_exceed_the_retry_wait_limit(self):
        UNSPLASH_CONFIG.access_keys = ["first"]
        UNSPLASH_CONFIG.max_requests_per_hour = 20
        dl = self.downloader(UnsplashDownloader, reply(200), reply(200))
        dl.search_photos("test", 1, 10)
        self.assertEqual(dl.get_hourly_requests_remaining(), 19)
        dl.search_photos("test", 1, 10)
        self.assertEqual(self.calls[1][1] - self.calls[0][1], 180)
        self.assertEqual(dl.get_hourly_requests_remaining(), 18)

    def test_stop_during_long_regular_pacing(self):
        PIXEL_CONFIG.request_interval = 180
        dl = self.downloader(PexelsDownloader, reply(200))
        dl.search_photos("test", 1, 10)
        start = self.now
        dl.should_stop = lambda: self.now > start
        self.assertEqual(dl.download_batch("test", 1)[0], 0)
        self.assertEqual(self.now - start, 0.25)
        self.assertEqual(len(self.calls), 1)

    def test_pause_counts_toward_retry_after(self):
        dl = self.downloader(PexelsDownloader, reply(429, **{"Retry-After": "60"}),
                             reply(200))
        start = self.now

        def pause_once():
            if start < self.now < start + 1:
                self.advance(90)
            return False

        dl.should_stop = pause_once
        dl.search_photos("test", 1, 10)
        self.assertEqual(self.calls[1][1] - start, 90.25)

    def test_frozen_clock_does_not_spin_or_retry_before_deadline(self):
        dl = self.downloader(PexelsDownloader, reply(429, **{"Retry-After": "1"}))
        dl.should_stop = lambda: False
        with patch("time.sleep", side_effect=[None] * 4) as sleep:
            with self.assertRaises(RuntimeError):
                dl.search_photos("test", 1, 10)
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(len(self.calls), 1)

    def test_reset_only_rate_limit_does_not_retry_before_the_deadline(self):
        dl = self.downloader(PexelsDownloader, reply(429, **{
            "X-Ratelimit-Reset": str(int(self.now + 300)),
        }))
        with self.assertRaises(RuntimeError):
            dl.search_photos("test", 1, 10)
        self.advance(299)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
        self.advance(1)
        self.assertEqual(dl.get_hourly_requests_remaining(), dl.max_requests_per_hour - 1)

    def test_stopped_wait_does_not_consume_a_retry(self):
        dl = self.downloader(PexelsDownloader, reply(429, **{"Retry-After": "60"}))
        start = self.now
        dl.should_stop = lambda: self.now > start
        self.assertEqual(dl.download_batch("test", 1)[0], 0)
        self.assertLessEqual(self.now - start, 0.25)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(dl.get_hourly_requests_remaining(), 0)
