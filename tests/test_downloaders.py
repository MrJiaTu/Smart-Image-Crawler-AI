"""End-to-end batch accounting against local search fixtures."""

import time
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
from requests import Response

from config import CONFIG, PIXEL_CONFIG
from pexels_downloader import PexelsDownloader
from storage import get_storage
from tests.support import CrawlerTestCase
from unsplash_downloader import UnsplashDownloader


def response(content):
    result = Response()
    result.status_code = 200
    result._content = content
    result._content_consumed = True
    return result


class DownloaderTests(CrawlerTestCase):
    def downloader(self, cls, *pages):
        dl = cls(max_workers=2)
        self.addCleanup(dl.close)
        dl.min_download_interval = 0

        def search(query, page, per_page, **kwargs):
            results = [
                {"id": str(pid), "src": {"small": str(pid)}, "urls": {"small": str(pid)}}
                for pid in pages[page - 1]
            ]
            if cls is PexelsDownloader:
                return {"photos": results, "total_results": per_page * len(pages)}
            return {"results": results, "total_pages": len(pages)}

        dl.search_photos = Mock(side_effect=search)
        dl.download_image = Mock(return_value=True)
        return dl

    def test_fill_remaining_budget_after_failures_and_duplicates(self):
        for cls in (PexelsDownloader, UnsplashDownloader):
            for concurrent in (True, False):
                with self.subTest(platform=cls, concurrent=concurrent), patch("time.sleep"):
                    prefix = str(concurrent)
                    ids = [prefix + str(i) for i in range(6)]
                    dl = self.downloader(cls, ids[:1], [ids[1], ids[1], *ids[2:]])
                    dl.download_image.side_effect = lambda url, path: url != ids[1]
                    count, files, duplicates, _ = dl.download_batch(
                        prefix, 3, use_concurrent=concurrent, size="small",
                    )
                    self.assertEqual(count, 3)
                    self.assertEqual(duplicates, 1)
                    self.assertCountEqual(
                        [Path(f).stem for f in files], [ids[0], *ids[2:4]]
                    )
                    requested = [c.args[0] for c in dl.download_image.call_args_list]
                    self.assertCountEqual(requested, ids[:4])

    def test_resume_partial_page_even_when_most_results_are_duplicates(self):
        for cls in (PexelsDownloader, UnsplashDownloader):
            with self.subTest(platform=cls):
                dl = self.downloader(cls, range(12))
                self.assertEqual(dl.download_batch("hill", 11)[0], 11)
                resumed = self.downloader(cls, range(12))
                count, files, _, _ = resumed.download_batch("hill", 1)
                self.assertEqual(count, 1)
                self.assertEqual(Path(files[0]).stem, "11")

    def test_platform_ids_do_not_include_global_and_backup_exclusions(self):
        CONFIG.storage_backend = "sqlite"
        for cls in (PexelsDownloader, UnsplashDownloader):
            with self.subTest(platform=cls):
                ids = ["global", "existing", "local"]
                if cls is PexelsDownloader:
                    ids.insert(0, "backup")
                dl = self.downloader(cls, ids)
                (dl.output_dir / "existing.jpg").touch()
                if cls is PexelsDownloader:
                    dl.backup_ids = {"backup"}
                count, files, duplicates, _ = dl.download_batch(
                    "hill", 1, global_downloaded_ids={"global"},
                )
                self.assertEqual(count, 1)
                self.assertEqual([Path(f).stem for f in files], ["local"])
                self.assertEqual(duplicates, len(ids) - 1)
                persisted = get_storage().load_all_platform_ids()
                self.assertEqual(persisted[dl.platform_name], ["local"])

    def test_only_valid_images_are_committed(self):
        dl = PexelsDownloader()
        self.addCleanup(dl.close)
        dl.min_download_interval = 0
        image = BytesIO()
        Image.new("RGB", (16, 16)).save(image, "JPEG")
        target = Path("test.jpg")
        for content in (b"<html>error</html>", image.getvalue()[:-10], image.getvalue()):
            with self.subTest(length=len(content)), patch.object(
                dl.session, "get", return_value=response(content)
            ):
                valid = content == image.getvalue()
                self.assertEqual(dl.download_image("image", str(target)), valid)
                self.assertEqual(target.exists(), valid)
                self.assertFalse(Path("test.jpg.tmp").exists())

    def test_stop_during_batch_preserves_finished_downloads(self):
        for cls in (PexelsDownloader, UnsplashDownloader):
            with self.subTest(platform=cls):
                dl = self.downloader(cls, range(10))
                dl.should_stop = lambda: dl.download_image.call_count >= 1
                count, files, _, _ = dl.download_batch("hill", 10)
                self.assertIn(count, (1, 2))
                self.assertEqual(len(files), count)
                resume = self.downloader(cls, range(10))
                self.assertEqual(resume.download_batch("hill", 10)[0], 10 - count)

    def test_stop_during_rate_limit(self):
        PIXEL_CONFIG.api_key = "offline"
        for cls in (PexelsDownloader, UnsplashDownloader):
            with self.subTest(platform=cls), patch("time.sleep") as sleep:
                dl = cls()
                self.addCleanup(dl.close)
                dl._last_request_time = time.time()
                dl.min_request_interval = 30
                dl.should_stop = lambda: sleep.called
                with patch.object(dl.session, "get", return_value=response(b"{}")) as get:
                    self.assertEqual(dl.download_batch("hill", 10)[0], 0)
                    self.assertLessEqual(sleep.call_args.args[0], 1)
                    get.assert_not_called()
