"""
Pexels Platform Downloader
===========================

Downloads images from Pexels API.
Supports sliding-window hourly rate limiting and backup-ID filtering.
"""

import os
import json
import time
import logging
from typing import List, Dict, Optional, Tuple
from pathlib import Path
from datetime import datetime
from collections import deque

from config import CONFIG, PIXEL_CONFIG
from base_downloader import BaseDownloader

logger = logging.getLogger(__name__)


class PexelsDownloader(BaseDownloader):
    """Pexels (Pixel) platform downloader."""

    MAX_PER_PAGE = 80  # Pexels API hard limit

    def __init__(self, output_dir: str = None, max_workers: int = None):
        # Sliding-window request tracking (must exist before super().__init__)
        self._request_times: deque = deque()

        # Backup IDs loaded from external file for extra dedup
        self.backup_ids = self._load_backup_ids()

        super().__init__(
            output_dir=output_dir or CONFIG.output_dir,
            max_workers=max_workers or PIXEL_CONFIG.max_concurrent,
            request_interval=PIXEL_CONFIG.request_interval,
            download_interval=PIXEL_CONFIG.download_interval,
            max_requests_per_hour=PIXEL_CONFIG.max_requests_per_hour,
            max_concurrent=PIXEL_CONFIG.max_concurrent,
        )

    # ------------------------------------------------------------------ #
    #  BaseDownloader abstract interface                                  #
    # ------------------------------------------------------------------ #

    @property
    def platform_name(self) -> str:
        return "pexels"

    def _setup_session_headers(self) -> None:
        self.session.headers.update({
            "Authorization": PIXEL_CONFIG.api_key,
            "User-Agent": "PicPixelAgent/1.0",
        })

    def get_download_url(self, photo: Dict, size: str = None) -> str:
        size = size or PIXEL_CONFIG.download_size
        size_map = {
            "original": "original",
            "large2x": "large2x",
            "large": "large",
            "medium": "medium",
            "small": "small",
        }
        src_key = size_map.get(size, "large")
        return photo.get("src", {}).get(src_key, "")

    def get_photo_id(self, photo: Dict) -> str:
        return str(photo.get("id", ""))

    def get_photo_description(self, photo: Dict) -> str:
        return photo.get("alt") or "pexels"

    # ------------------------------------------------------------------ #
    #  Backup ID loading                                                  #
    # ------------------------------------------------------------------ #

    def _load_backup_ids(self) -> set:
        """Load pre-existing downloaded IDs from backup file for filtering."""
        backup_file = PIXEL_CONFIG.backup_file
        if not backup_file:
            return set()

        backup_path = Path(backup_file)
        if not backup_path.exists():
            logger.info("[Pexels] Backup file not found: %s", backup_file)
            return set()

        try:
            with open(backup_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            downloaded_ids = data.get("downloaded_ids", [])
            backup_ids = {str(vid) for vid in downloaded_ids}
            logger.info("[Pexels] Loaded %d backup IDs from %s",
                        len(backup_ids), backup_file)
            return backup_ids
        except Exception as e:
            logger.warning("[Pexels] Failed to load backup file: %s", e)
            return set()

    # ------------------------------------------------------------------ #
    #  Rate limiting                                                      #
    # ------------------------------------------------------------------ #

    def _hourly_rate_limit(self) -> None:
        """Sliding-window hourly rate limiting (single key)."""
        with self._hourly_limit_lock:
            now = time.time()
            window_start = now - 3600

            while self._request_times and self._request_times[0] < window_start:
                self._request_times.popleft()

            current_count = len(self._request_times)
            if current_count >= self.max_requests_per_hour:
                wait_until = self._request_times[0] + 3600
                wait_seconds = max(0, wait_until - now)

                if wait_seconds > 0:
                    logger.info(
                        "[Rate Limit] Hourly quota reached (%d), waiting %.0fs",
                        self.max_requests_per_hour, wait_seconds,
                    )
                    while wait_seconds > 0:
                        sleep_time = min(30, wait_seconds)
                        time.sleep(sleep_time)
                        wait_seconds -= sleep_time
                        if wait_seconds > 0:
                            logger.info("[Rate Limit] %.0f seconds remaining...",
                                        wait_seconds)
                    logger.info("[Rate Limit] Wait complete, resuming.")

            self._request_times.append(now)

    def get_hourly_requests_remaining(self) -> int:
        with self._hourly_limit_lock:
            now = time.time()
            window_start = now - 3600
            while self._request_times and self._request_times[0] < window_start:
                self._request_times.popleft()
            return max(0, self.max_requests_per_hour - len(self._request_times))

    # ------------------------------------------------------------------ #
    #  Search                                                             #
    # ------------------------------------------------------------------ #

    def search_photos(self, query: str, page: int, per_page: int,
                      **kwargs) -> Dict:
        """Search Pexels images with rate limiting and retry."""
        if not PIXEL_CONFIG.api_key:
            raise RuntimeError("Pexels API Key not configured")

        per_page = min(per_page, self.MAX_PER_PAGE)
        params = {"query": query, "page": page, "per_page": per_page}

        if kwargs.get("orientation"):
            orientation_map = {
                "landscape": "landscape",
                "portrait": "portrait",
                "square": "square",
            }
            params["orientation"] = orientation_map.get(
                kwargs["orientation"], ""
            )

        self._rate_limit(is_download=False)
        self._hourly_rate_limit()

        resp = self.session.get(
            "https://api.pexels.com/v1/search",
            params=params, timeout=15,
        )

        if resp.status_code == 401:
            raise RuntimeError("Pexels API Key invalid")

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 60))
            logger.info("Rate limited, waiting %ds to retry...", retry_after)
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
        if self.backup_ids:
            downloaded_ids.update(self.backup_ids)

        downloaded = 0
        page = self.progress["page"]
        downloaded_files: List[str] = []
        duplicate_count = 0
        total_searched = 0

        per_page = per_page or self.MAX_PER_PAGE

        remaining = self.get_hourly_requests_remaining()
        logger.info("[%s] Searching: \"%s\", target: %d",
                    self.platform_name, query, total_images)
        logger.info("[%s] Concurrency: %s, per_page: %d, quota: %d/hour",
                    self.platform_name,
                    "ON" if use_concurrent else "OFF",
                    per_page, remaining)

        self._download_count = 0

        if downloaded >= total_images:
            logger.info("Target already reached (%d/%d)", downloaded, total_images)
            return downloaded, downloaded_files, 0, 0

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

                results = data.get("photos", [])
                total_results = data.get("total_results", 0)
                per_page_value = data.get("per_page", per_page)
                total_pages = (
                    (total_results + per_page_value - 1) // per_page_value
                    if total_results > 0 else 1
                )

                if not results:
                    logger.info("No more search results.")
                    break

                total_searched += len(results)

                # Filter already-downloaded photos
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
                page_duplicate_rate = skipped / len(results) if results else 0

                if page_duplicate_rate >= 0.8:
                    logger.info(
                        "Page %d duplicate rate too high (%.0f%%), skipping keyword.",
                        page, page_duplicate_rate * 100,
                    )
                    break

                if not photos_to_download:
                    if page == 1:
                        logger.info("Page 1 all duplicates, skipping keyword.")
                        break
                    page += 1
                    if page > total_pages:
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

                self._update_progress(downloaded_ids, downloaded, page)

                page += 1
                self.progress["page"] = page
                self._save_progress()

                if page > total_pages:
                    break

                time.sleep(0.5)

        except KeyboardInterrupt:
            logger.info("Interrupted (Ctrl+C), progress saved.")

        logger.info("[%s] Done: %d downloaded, %d duplicates",
                    self.platform_name, downloaded, duplicate_count)

        self._cleanup_progress_on_complete(total_images, downloaded)
        return downloaded, downloaded_files, duplicate_count, total_searched
