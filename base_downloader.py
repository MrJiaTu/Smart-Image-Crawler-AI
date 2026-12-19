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
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Lock
from abc import ABC, abstractmethod

from PIL import Image

from storage import get_storage

logger = logging.getLogger(__name__)


class _DownloadStopped(Exception):
    """Internal control signal for interruptible throttling."""


def _retry_delay(header: str, now: float) -> float:
    """Support both HTTP Retry-After formats and avoid tight retries."""
    value = header.strip()
    if value.isascii() and value.isdigit():
        return max(1, float(value))
    try:
        return max(1, parsedate_to_datetime(value).timestamp() - now)
    except (TypeError, ValueError, OverflowError, OSError):
        return 60


@dataclass
class _SearchKey:
    authorization: str = field(repr=False)
    timestamps: deque = field(default_factory=deque)
    cooldown_until: float = 0
    server_remaining: int | None = None
    reset_at: float = 0

    def capacity(self, now: float, limit: int) -> tuple[int, float]:
        """Read the sliding window and any stricter provider limits."""
        used = sum(t > now - 3600 for t in self.timestamps)
        remaining = max(0, limit - used)
        ready_at = self.cooldown_until
        if used >= limit > 0:
            ready_at = max(ready_at, self.timestamps[-limit] + 3600)
        if self.server_remaining is not None and now < self.reset_at:
            remaining = min(remaining, self.server_remaining)
            if self.server_remaining == 0:
                ready_at = max(ready_at, self.reset_at)
        return (remaining if ready_at <= now else 0), ready_at

    def reserve(self, now: float) -> None:
        while self.timestamps and self.timestamps[0] <= now - 3600:
            self.timestamps.popleft()
        self.timestamps.append(now)
        if self.server_remaining is not None and now < self.reset_at:
            self.server_remaining -= 1

    def observe(self, response: requests.Response, now: float) -> bool:
        """Apply server hints even on the last attempt. Return whether to retry."""
        headers = response.headers
        status = response.status_code
        retry_after = headers.get("Retry-After", "").strip()
        remaining = headers.get("X-Ratelimit-Remaining", "").strip()
        reset = headers.get("X-Ratelimit-Reset", "").strip()
        reset_at = float(reset) if reset.isdecimal() else 0
        quota_signal = bool(retry_after) or remaining == "0"
        retry = status == 429 or (status == 403 and quota_signal)
        if status in (401, 403) and not retry:
            self.cooldown_until = float("inf")
            raise RuntimeError(f"Search permission denied (HTTP {status})")
        if retry:
            until = now + _retry_delay(retry_after, now)
            if reset_at > now and not retry_after:
                until = reset_at
            elif not remaining:
                until = max(until, reset_at)
            self.cooldown_until = max(self.cooldown_until, until)
        if remaining.isdecimal():
            self.server_remaining = int(remaining)
            if reset_at > now:
                self.reset_at = reset_at
            elif self.reset_at <= now:
                self.reset_at = self.cooldown_until if retry else now + 3600
        return retry


class BaseDownloader(ABC):
    """Abstract base class for all platform downloaders."""

    MAX_PER_PAGE: int
    MAX_SEARCH_ATTEMPTS = 3
    MAX_QUOTA_WAIT = 120
    min_key_interval = 0.0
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
        auth = self._setup_session_headers()
        self._keys = [_SearchKey(value) for value in dict.fromkeys(auth) if value]

        # Rate limiting state
        self._last_request_time: float | None = None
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
    def _setup_session_headers(self) -> List[str]:
        """Set common headers and return the search authorization values."""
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
        deadline = time.time() + seconds
        while seconds > 0:
            # The controller may block here while paused. Include that time
            # in the delay and keep a finite budget if the clock stands still.
            self._check_stop()
            seconds = min(seconds, deadline - time.time())
            if seconds <= 0:
                return
            step = min(seconds, 0.25)
            time.sleep(step)
            seconds -= step
        self._check_stop()

    def _throttle_download(self) -> None:
        with self._rate_lock:
            delay = self.min_download_interval - (time.time() - self._last_download_time)
            if delay > 0:
                self._sleep(delay)
            self._last_download_time = time.time()

    def get_hourly_requests_remaining(self, *, ready_only: bool = False) -> int:
        """Read quota without reserving it, optionally excluding paced keys."""
        with self._hourly_limit_lock:
            now = time.time()
            if (ready_only and self._last_request_time is not None
                    and self._last_request_time + self.min_request_interval > now):
                return 0
            return sum(
                key.capacity(now, self.max_requests_per_hour)[0] for key in self._keys
                if not ready_only or not key.timestamps
                or key.timestamps[-1] + self.min_key_interval <= now
            )

    def _reserve_search(self, retrying: bool = False) -> _SearchKey:
        """Choose and charge one key atomically. Never sleep with the lock held."""
        for check in range(2):
            self._check_stop()
            with self._hourly_limit_lock:
                now = time.time()
                earliest = (self._last_request_time + self.min_request_interval
                            if self._last_request_time is not None else now)
                if self.max_requests_per_hour <= 0:
                    raise RuntimeError("No hourly search budget configured")
                next_ready = float("inf")
                has_quota = False
                for i, key in enumerate(self._keys):
                    available, ready_at = key.capacity(now, self.max_requests_per_hour)
                    if available:
                        has_quota = True
                    if key.timestamps:
                        ready_at = max(ready_at, key.timestamps[-1] + self.min_key_interval)
                    if available and max(earliest, ready_at) <= now:
                        key.reserve(now)
                        self._last_request_time = now
                        self._keys.append(self._keys.pop(i))
                        return key
                    next_ready = min(next_ready, ready_at)
                if not self._keys and earliest <= now:
                    raise RuntimeError(f"{self.platform_name} API key not configured")
                delay = max(earliest, next_ready if self._keys else now) - now

            # Ordinary pacing of a usable key may exceed the retry budget.
            if check or ((retrying or not has_quota) and delay > self.MAX_QUOTA_WAIT):
                raise RuntimeError(f"{self.platform_name} search quota unavailable")
            logger.info("[%s] Next search slot in %.1fs", self.platform_name, delay)
            self._sleep(delay)

    def _search(self, url: str, params: Dict) -> Dict:
        for attempt in range(self.MAX_SEARCH_ATTEMPTS):
            key = self._reserve_search(retrying=attempt > 0)
            response = self.session.get(
                url, params=params, timeout=15, headers={"Authorization": key.authorization},
            )
            with self._hourly_limit_lock:
                retry = key.observe(response, time.time())
            if not retry:
                response.raise_for_status()
                return response.json()
        raise RuntimeError(f"{self.platform_name} search retry limit reached")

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
                        self._throttle_download()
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
