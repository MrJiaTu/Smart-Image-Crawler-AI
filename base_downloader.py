"""
Base Platform Downloader
========================

Abstract base class for platform-specific downloaders.
Extracts common logic: progress management, rate limiting,
image downloading, concurrent batch download, session management.
"""

import os
import time
import logging
import requests
from typing import AbstractSet, Callable, List, Dict, Tuple
from pathlib import Path
from datetime import datetime
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Lock
from abc import ABC, abstractmethod

from PIL import Image

from storage import get_storage

logger = logging.getLogger(__name__)


class _DownloadStopped(Exception):
    """Internal control signal for interruptible throttling."""


class BaseDownloader(ABC):
    """Abstract base class for all platform downloaders."""

    MAX_PER_PAGE: int
    should_stop: Callable[[], bool] | None = None
    backup_ids: AbstractSet[str] = frozenset()

    # Image file extensions recognized as valid downloads
    IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}

    def __init__(self, output_dir: str, max_workers: int,
                 request_interval: float, download_interval: float,
                 max_requests_per_hour: int, max_concurrent: int):
        """
        Initialize base downloader.

        Args:
            output_dir: Directory to save downloaded images.
            max_workers: Max concurrent download threads.
            request_interval: Minimum seconds between API requests.
            download_interval: Minimum seconds between image downloads.
            max_requests_per_hour: Hourly API request quota.
            max_concurrent: Max concurrent connections for downloads.
        """
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(exist_ok=True)

        self.max_workers = max_workers or max_concurrent
        self.min_request_interval = request_interval
        self.min_download_interval = download_interval
        self.max_requests_per_hour = max_requests_per_hour

        # Load saved progress from the storage backend
        self.progress = self._load_progress()

        # HTTP session for connection reuse
        self.session = requests.Session()
        self._setup_session_headers()

        # Rate limiting state
        self._last_request_time: float = 0
        self._last_download_time: float = 0
        self._rate_lock = Lock()
        self._hourly_limit_lock = Lock()

        logger.info(
            "[%s] Initialized: workers=%d, request_interval=%.1fs, "
            "download_interval=%.1fs, hourly_quota=%d",
            self.platform_name, self.max_workers,
            self.min_request_interval, self.min_download_interval,
            self.max_requests_per_hour
        )

    # ------------------------------------------------------------------ #
    #  Abstract interface — subclasses MUST implement these               #
    # ------------------------------------------------------------------ #

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """Platform identifier, e.g. 'unsplash' or 'pexels'."""
        ...

    @abstractmethod
    def _setup_session_headers(self) -> None:
        """Set platform-specific HTTP headers on self.session."""
        ...

    @abstractmethod
    def search_photos(self, query: str, page: int, per_page: int, **kwargs) -> Dict:
        """Search the platform API. Must apply rate limiting internally."""
        ...

    @abstractmethod
    def get_download_url(self, photo: Dict, size: str = None) -> str:
        """Extract the image download URL from a search result dict."""
        ...

    @abstractmethod
    def get_photo_id(self, photo: Dict) -> str:
        """Extract the unique photo ID from a search result dict."""
        ...

    @abstractmethod
    def get_photo_description(self, photo: Dict) -> str:
        """Extract a human-readable description from a search result dict."""
        ...

    @abstractmethod
    def _hourly_rate_limit(self) -> None:
        """Enforce hourly request quota. Platform-specific implementation."""
        ...

    @abstractmethod
    def get_hourly_requests_remaining(self) -> int:
        """Return how many API requests remain in the current hour."""
        ...

    @abstractmethod
    def _parse_page(self, data: Dict, per_page: int) -> Tuple[List[Dict], int]:
        """Return photos and page count from the platform response."""
        ...

    # ------------------------------------------------------------------ #
    #  Common: progress persistence                                       #
    # ------------------------------------------------------------------ #

    def _load_progress(self) -> Dict:
        """Load download progress from the storage backend."""
        saved = get_storage().load_platform_progress(self.platform_name)
        if saved is not None:
            return saved

        return {
            "query": "",
            "page": 1,
            "downloaded_ids": [],
            "total_downloaded": 0,
            "last_update": None,
        }

    def _save_progress(self, new_ids: List[str]) -> None:
        """Persist the cursor and this platform's successes, never filter-only IDs."""
        self.progress["downloaded_ids"].extend(new_ids)
        self.progress["last_update"] = datetime.now().isoformat()
        storage = get_storage()
        progress = self.progress
        if storage.backend_name == "sqlite":
            # The SQLite backend appends IDs, JSON requires the full snapshot.
            progress = {**progress, "downloaded_ids": new_ids}
        storage.save_platform_progress(self.platform_name, progress)

    # ------------------------------------------------------------------ #
    #  Common: rate limiting                                              #
    # ------------------------------------------------------------------ #

    def _check_stop(self) -> None:
        if self.should_stop and self.should_stop():
            raise _DownloadStopped

    def _sleep(self, seconds: float) -> None:
        """Poll the controller during long waits, always on the caller thread."""
        if not self.should_stop:
            time.sleep(seconds)
            return
        while seconds > 0:
            self._check_stop()
            step = min(seconds, 0.25)
            time.sleep(step)
            seconds -= step
        self._check_stop()

    def _rate_limit(self, is_download: bool = False) -> None:
        """Simple interval-based rate limiting (thread-safe)."""
        with self._rate_lock:
            now = time.time()
            if is_download:
                elapsed = now - self._last_download_time
                wait = self.min_download_interval - elapsed
                if wait > 0:
                    self._sleep(wait)
                self._last_download_time = time.time()
            else:
                elapsed = now - self._last_request_time
                wait = self.min_request_interval - elapsed
                if wait > 0:
                    self._sleep(wait)
                self._last_request_time = time.time()

    # ------------------------------------------------------------------ #
    #  Common: filename sanitisation                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def sanitize_filename(text: str, max_len: int = 50) -> str:
        """Remove illegal characters and truncate filename."""
        safe = "".join(
            c if c.isalnum() or c in (" ", "-", "_") else "_"
            for c in text
        )
        return safe.strip()[:max_len]

    # ------------------------------------------------------------------ #
    #  Common: single-image download                                    #
    # ------------------------------------------------------------------ #

    def download_image(self, url: str, filepath: str) -> bool:
        """Publish only a fully decodable image. The scheduler throttles starts."""
        tmp = Path(filepath + ".tmp")
        try:
            # API credentials are for searches, not for the image CDN.
            with self.session.get(url, stream=True, timeout=30,
                                  headers={"Authorization": None}) as resp:
                resp.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in resp.iter_content(chunk_size=8192):
                        f.write(chunk)

            with Image.open(tmp) as image:
                image.verify()
            # verify() alone doesn't read JPEG pixel data.
            with Image.open(tmp) as image:
                image.load()
            os.replace(tmp, filepath)
            return True
        except Exception as e:
            logger.warning("[%s] Download failed: %s", self.platform_name, e)
            tmp.unlink(missing_ok=True)
            return False

    def _download_page(
        self, candidates: List[Dict], limit: int, save_dir: Path,
        size: str, workers: int,
    ) -> Tuple[List[str], bool, bool]:
        """Return new files, whether candidates remain, and whether stopped."""
        files = []
        pending = {}
        submitted = 0
        stopped = False
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while True:
                # Reserve one slot for every in-flight image. A failure frees
                # its slot for another candidate from the same page.
                try:
                    while (not stopped and submitted < len(candidates)
                           and len(pending) < min(workers, limit - len(files))):
                        self._check_stop()
                        self._rate_limit(is_download=True)
                        photo = candidates[submitted]
                        path = str(save_dir / f"{self.get_photo_id(photo)}.jpg")
                        url = self.get_download_url(photo, size)
                        pending[pool.submit(self.download_image, url, path)] = path
                        submitted += 1
                except _DownloadStopped:
                    stopped = True

                if not pending:
                    break
                timeout = 0.25 if self.should_stop and not stopped else None
                done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                if not done and self.should_stop:
                    stopped = self.should_stop()
                for future in done:
                    path = pending.pop(future)
                    if future.result():
                        files.append(path)
                        logger.info("[%s] Downloaded: %s", self.platform_name, path)

        return files, submitted < len(candidates), stopped

    def download_batch(
        self, query: str, total_images: int, per_page: int = None,
        orientation: str = None, size: str = None,
        use_concurrent: bool = True, category: str = None,
        global_downloaded_ids: set = None,
    ) -> Tuple[int, List[str], int, int]:
        """Download at most total_images new files, retaining a resumable page."""
        save_dir = self.output_dir / category if category else self.output_dir
        save_dir.mkdir(parents=True, exist_ok=True)
        per_page = min(per_page or self.MAX_PER_PAGE, self.MAX_PER_PAGE)
        workers = self.max_workers if use_concurrent else 1

        # A change of search parameters resets the cursor, not the ID ledger.
        cursor = {"query": query, "per_page": per_page, "orientation": orientation}
        if any(self.progress.get(k, v) != v for k, v in cursor.items()):
            self.progress["page"] = 1
        self.progress.update(cursor)
        page = self.progress["page"]
        known = set(self.progress["downloaded_ids"])
        excluded = global_downloaded_ids or set()
        files = []
        duplicates = searched = 0
        logger.info("[%s] Searching: %s, target: %d", self.platform_name, query, total_images)

        try:
            while len(files) < total_images:
                self._check_stop()
                try:
                    data = self.search_photos(query, page, per_page, orientation=orientation)
                except (RuntimeError, requests.RequestException) as exc:
                    logger.error("[%s] Search failed: %s", self.platform_name, exc)
                    break
                results, pages = self._parse_page(data, per_page)
                if not results:
                    break

                searched += len(results)
                candidates = []
                for photo in results:
                    pid = self.get_photo_id(photo)
                    if not pid:
                        continue
                    if (pid in known or pid in excluded or pid in self.backup_ids
                            or (save_dir / f"{pid}.jpg").exists()):
                        duplicates += 1
                        continue
                    known.add(pid)
                    candidates.append(photo)

                new_files, partial, stopped = self._download_page(
                    candidates, total_images - len(files), save_dir, size, workers,
                )
                files.extend(new_files)
                # Re-fetch a partially consumed page on resume. The platform
                # ledger skips completed images without storing expiring URLs.
                if not partial:
                    page += 1
                self.progress["page"] = page
                self.progress["total_downloaded"] = len(files)
                self._save_progress([Path(f).stem for f in new_files])
                if stopped or len(files) >= total_images or page > pages:
                    break
                if not candidates:
                    logger.info("[%s] Duplicate page, skipping keyword.", self.platform_name)
                    break
                self._sleep(0.5)
        except _DownloadStopped:
            logger.info("[%s] Download stopped", self.platform_name)

        logger.info("[%s] Done: %d downloaded, %d duplicates, %d searched",
                    self.platform_name, len(files), duplicates, searched)
        return len(files), files, duplicates, searched

    # ------------------------------------------------------------------ #
    #  Common: session lifecycle                                          #
    # ------------------------------------------------------------------ #

    def close(self) -> None:
        """Close the underlying HTTP session."""
        self.session.close()

    def __del__(self):
        try:
            self.session.close()
        except Exception:
            pass
