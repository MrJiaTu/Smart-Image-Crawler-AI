"""
Unsplash Platform Downloader
=============================

Downloads images from Unsplash API.
Supports multi-key rotation and sliding-window hourly rate limiting.
"""

import os
import time
import logging
from typing import List, Dict, Optional, Tuple
from pathlib import Path
from datetime import datetime
from collections import deque

from config import CONFIG, UNSPLASH_CONFIG
from base_downloader import BaseDownloader

logger = logging.getLogger(__name__)


class UnsplashDownloader(BaseDownloader):
    """Unsplash platform downloader with multi-key rotation."""

    MAX_PER_PAGE = 30  # Unsplash API hard limit

    def __init__(self, output_dir: str = None, max_workers: int = None):
        # Parse multi-key support
        if UNSPLASH_CONFIG.access_keys:
            self.api_keys = list(UNSPLASH_CONFIG.access_keys)
        else:
            self.api_keys = [UNSPLASH_CONFIG.access_key] if UNSPLASH_CONFIG.access_key else [""]

        self.current_key_index = 0

        # Calculate adaptive request interval for multi-key parallelism
        num_keys = max(1, len(self.api_keys))
        ideal_interval = 3600.0 / UNSPLASH_CONFIG.max_requests_per_hour / num_keys
        self.adaptive_request_interval = max(
            UNSPLASH_CONFIG.request_interval, ideal_interval
        )

        # Sliding-window per-key tracking (must exist before super().__init__)
        self._key_request_times: List[deque] = [deque() for _ in self.api_keys]
        self._key_last_request_time: List[float] = [0.0] * num_keys

        super().__init__(
            output_dir=output_dir or CONFIG.output_dir,
            max_workers=max_workers or UNSPLASH_CONFIG.max_concurrent,
            request_interval=UNSPLASH_CONFIG.request_interval,
            download_interval=UNSPLASH_CONFIG.download_interval,
            max_requests_per_hour=UNSPLASH_CONFIG.max_requests_per_hour,
            max_concurrent=UNSPLASH_CONFIG.max_concurrent,
        )

        logger.info(
            "[Unsplash] %d API key(s), adaptive interval=%.1fs",
            len(self.api_keys), self.adaptive_request_interval,
        )

    # ------------------------------------------------------------------ #
    #  BaseDownloader abstract interface                                  #
    # ------------------------------------------------------------------ #

    @property
    def platform_name(self) -> str:
        return "unsplash"

    def _setup_session_headers(self) -> None:
        self.session.headers.update({
            "Accept-Version": "v1",
            "Authorization": f"Client-ID {self.api_keys[0]}",
            "User-Agent": "PicPixelAgent/1.0",
        })

    def get_download_url(self, photo: Dict, size: str = None) -> str:
        urls = photo.get("urls", {})
        size = size or UNSPLASH_CONFIG.download_size
        return urls.get(size, urls.get("full", ""))

    def get_photo_id(self, photo: Dict) -> str:
        return photo.get("id", "")

    def get_photo_description(self, photo: Dict) -> str:
        return photo.get("description") or photo.get("alt_description") or "unsplash"

    # ------------------------------------------------------------------ #
    #  Rate limiting (multi-key aware)                                    #
    # ------------------------------------------------------------------ #

    def _rate_limit(self, is_download: bool = False) -> None:
        """Smart rate limiting with multi-key rotation."""
        with self._rate_lock:
            now = time.time()
            if is_download:
                elapsed = now - self._last_download_time
                wait = self.min_download_interval - elapsed
                if wait > 0:
                    time.sleep(wait)
                self._last_download_time = time.time()
                return

            num_keys = max(1, len(self.api_keys))
            if num_keys > 1:
                # Multi-key: find key with shortest wait
                best_key = 0
                min_wait = float("inf")
                for i in range(num_keys):
                    elapsed_i = now - self._key_last_request_time[i]
                    wait_i = max(0.0, self.adaptive_request_interval - elapsed_i)
                    if wait_i < min_wait:
                        min_wait = wait_i
                        best_key = i

                if best_key != self.current_key_index:
                    self.current_key_index = best_key
                    self.session.headers["Authorization"] = (
                        f"Client-ID {self.api_keys[best_key]}"
                    )

                if min_wait > 0:
                    time.sleep(min_wait)
                self._key_last_request_time[best_key] = time.time()
            else:
                elapsed = now - self._last_request_time
                wait = self.adaptive_request_interval - elapsed
                if wait > 0:
                    time.sleep(wait)
                self._last_request_time = time.time()

    def _hourly_rate_limit(self) -> None:
        """Multi-key sliding-window hourly rate limiting."""
        with self._hourly_limit_lock:
            now = time.time()
            window_start = now - 3600

            best_key = -1
            min_wait = float("inf")
            min_wait_key = 0

            for i in range(len(self.api_keys)):
                key_times = self._key_request_times[i]
                while key_times and key_times[0] < window_start:
                    key_times.popleft()

                if len(key_times) < self.max_requests_per_hour:
                    best_key = i
                    break

                wait_until = key_times[0] + 3600
                wait_seconds = max(0, wait_until - now)
                if wait_seconds < min_wait:
                    min_wait = wait_seconds
                    min_wait_key = i

            if best_key >= 0:
                if best_key != self.current_key_index:
                    logger.info(
                        "[Key Rotation] Key #%d exhausted, switching to Key #%d",
                        self.current_key_index + 1, best_key + 1,
                    )
                    self.current_key_index = best_key
                    self.session.headers["Authorization"] = (
                        f"Client-ID {self.api_keys[best_key]}"
                    )
            else:
                total_keys = len(self.api_keys)
                logger.info(
                    "[Rate Limit] All %d keys reached hourly limit (%d/key)",
                    total_keys, self.max_requests_per_hour,
                )
                logger.info(
                    "[Rate Limit] Waiting for Key #%d recovery (~%.0fs)...",
                    min_wait_key + 1, min_wait,
                )
                wait_seconds = min_wait
                while wait_seconds > 0:
                    sleep_time = min(30, wait_seconds)
                    time.sleep(sleep_time)
                    wait_seconds -= sleep_time
                    if wait_seconds > 0:
                        logger.info("[Rate Limit] %.0f seconds remaining...",
                                    wait_seconds)

                logger.info("[Rate Limit] Wait complete, resuming.")
                now = time.time()
                window_start = now - 3600
                for i in range(len(self.api_keys)):
                    key_times = self._key_request_times[i]
                    while key_times and key_times[0] < window_start:
                        key_times.popleft()
                    if len(key_times) < self.max_requests_per_hour:
                        self.current_key_index = i
                        self.session.headers["Authorization"] = (
                            f"Client-ID {self.api_keys[i]}"
                        )
                        break

            self._key_request_times[self.current_key_index].append(time.time())

    def get_hourly_requests_remaining(self) -> int:
        with self._hourly_limit_lock:
            now = time.time()
            window_start = now - 3600
            total = 0
            for i in range(len(self.api_keys)):
                key_times = self._key_request_times[i]
                while key_times and key_times[0] < window_start:
                    key_times.popleft()
                total += max(0, self.max_requests_per_hour - len(key_times))
            return total

    # ------------------------------------------------------------------ #
    #  Search                                                             #
    # ------------------------------------------------------------------ #

    def search_photos(self, query: str, page: int, per_page: int,
                      **kwargs) -> Dict:
        """Search Unsplash images with rate limiting and retry."""
        self._rate_limit(is_download=False)
        self._hourly_rate_limit()

        params = {"query": query, "page": page, "per_page": per_page}
        if kwargs.get("orientation"):
            params["orientation"] = kwargs["orientation"]

        resp = self.session.get(
            "https://api.unsplash.com/search/photos",
            params=params, timeout=15,
        )

        if resp.status_code == 401:
            raise RuntimeError("Unsplash Access Key invalid")

        if resp.status_code == 403:
            logger.info("[Rate Limit] Key #%d got 403, trying switch...",
                        self.current_key_index + 1)
            with self._hourly_limit_lock:
                key_times = self._key_request_times[self.current_key_index]
                while len(key_times) < self.max_requests_per_hour:
                    key_times.append(time.time())
            old_key = self.current_key_index
            self._hourly_rate_limit()
            if self.current_key_index != old_key:
                logger.info("[Key Rotation] Switched to Key #%d, retrying",
                            self.current_key_index + 1)
            return self.search_photos(query, page, per_page, **kwargs)

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 60))
            logger.info("[Rate Limit] Key #%d server-limited",
                        self.current_key_index + 1)
            with self._hourly_limit_lock:
                key_times = self._key_request_times[self.current_key_index]
                while len(key_times) < self.max_requests_per_hour:
                    key_times.append(time.time())
            logger.info("Waiting %ds to retry...", retry_after)
            time.sleep(retry_after)
            return self.search_photos(query, page, per_page, **kwargs)

        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------ #
    #  Batch download                                                     #
    # ------------------------------------------------------------------ #

    def download_batch(
        self, query: str, total_images: int, per_page: int = None,
        orientation: str = None, size: str = None,
        use_concurrent: bool = True, category: str = None,
        global_downloaded_ids: set = None,
    ) -> Tuple[int, List[str], int, int]:
        save_dir = self.output_dir / category if category else self.output_dir
        save_dir.mkdir(parents=True, exist_ok=True)

        self._reset_progress_for_query(query)

        downloaded_ids = set(self.progress["downloaded_ids"])
        if global_downloaded_ids:
            downloaded_ids.update(global_downloaded_ids)

        downloaded = 0
        page = self.progress["page"]
        downloaded_files: List[str] = []
        duplicate_count = 0
        total_searched = 0

        per_page = per_page or self.MAX_PER_PAGE

        logger.info(
            "[%s] Searching: \"%s\", target: %d",
            self.platform_name, query, total_images,
        )
        logger.info(
            "[%s] Keys: %d, quota: %d/key/hour, interval=%.1fs",
            self.platform_name, len(self.api_keys),
            self.max_requests_per_hour, self.adaptive_request_interval,
        )

        self._download_count = 0

        if downloaded >= total_images:
            logger.info("Target already reached (%d/%d)", downloaded, total_images)
            return downloaded, downloaded_files, duplicate_count, total_searched

        try:
            while downloaded < total_images:
                try:
                    search_kwargs = {}
                    if orientation:
                        search_kwargs["orientation"] = orientation
                    data = self.search_photos(query, page, per_page, **search_kwargs)
                except RuntimeError as e:
                    logger.error("Search error: %s", e)
                    break

                results = data.get("results", [])
                total_pages = data.get("total_pages", 1)

                if not results:
                    logger.info("No more search results.")
                    break

                total_searched += len(results)

                # Early duplicate detection: skip keyword if first 10 are dupes
                early_dupes = sum(
                    1 for photo in results[:10]
                    if self.get_photo_id(photo) in downloaded_ids
                )
                if early_dupes >= min(10, len(results)):
                    duplicate_count += early_dupes
                    logger.info("First %d images are all duplicates, skipping keyword.",
                                min(10, len(results)))
                    break

                # Filter photos to download
                photos_to_download: List[Dict] = []
                skipped = 0
                for photo in results:
                    if downloaded >= total_images:
                        break
                    pid = self.get_photo_id(photo)
                    if pid not in downloaded_ids:
                        photos_to_download.append(photo)
                    else:
                        skipped += 1
                duplicate_count += skipped

                if not photos_to_download:
                    page += 1
                    if total_pages and page > total_pages:
                        break
                    continue

                # Download
                if use_concurrent and len(photos_to_download) > 1:
                    new_dl, new_files, new_dups = self._run_concurrent_download(
                        photos_to_download, total_images, save_dir,
                        downloaded_ids, page,
                    )
                else:
                    new_dl, new_files, new_dups = self._run_serial_download(
                        photos_to_download, total_images, save_dir,
                        downloaded_ids, downloaded, size,
                    )

                downloaded += new_dl
                downloaded_files.extend(new_files)
                duplicate_count += new_dups

                # Update progress
                self._update_progress(downloaded_ids, downloaded, page)

                page += 1
                self.progress["page"] = page
                self._save_progress()

                if total_pages and page > total_pages:
                    break

                time.sleep(0.5)

        except KeyboardInterrupt:
            logger.info("Interrupted (Ctrl+C), progress saved.")

        remaining = self.get_hourly_requests_remaining()
        total_capacity = len(self.api_keys) * self.max_requests_per_hour
        logger.info(
            "[%s] Done: %d downloaded, %d duplicates, %d searched",
            self.platform_name, downloaded, duplicate_count, total_searched,
        )
        logger.info("[%s] Remaining quota: %d/%d",
                    self.platform_name, remaining, total_capacity)

        self._cleanup_progress_on_complete(total_images, downloaded)
        return downloaded, downloaded_files, duplicate_count, total_searched
