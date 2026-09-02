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
from typing import List, Dict, Optional, Tuple
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from abc import ABC, abstractmethod

from storage import get_storage

logger = logging.getLogger(__name__)


class BaseDownloader(ABC):
    """Abstract base class for all platform downloaders."""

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

        # Download statistics
        self._download_count: int = 0
        self._download_lock = Lock()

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
    def download_batch(self, query: str, total_images: int,
                       per_page: int = None, orientation: str = None,
                       size: str = None, use_concurrent: bool = True,
                       category: str = None,
                       global_downloaded_ids: set = None
                       ) -> Tuple[int, List[str], int, int]:
        """
        Batch download images for a search query.

        Returns:
            (download_count, file_paths, duplicate_count, total_searched)
        """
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

    def _save_progress(self) -> None:
        """Write download progress to the storage backend."""
        get_storage().save_platform_progress(
            self.platform_name, self.progress
        )

    # ------------------------------------------------------------------ #
    #  Common: rate limiting                                              #
    # ------------------------------------------------------------------ #

    def _rate_limit(self, is_download: bool = False) -> None:
        """Simple interval-based rate limiting (thread-safe)."""
        with self._rate_lock:
            now = time.time()
            if is_download:
                elapsed = now - self._last_download_time
                wait = self.min_download_interval - elapsed
                if wait > 0:
                    time.sleep(wait)
                self._last_download_time = time.time()
            else:
                elapsed = now - self._last_request_time
                wait = self.min_request_interval - elapsed
                if wait > 0:
                    time.sleep(wait)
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
        """
        Download a single image with rate limiting.

        Returns:
            True on success, False on failure.
        """
        tmp_filepath = filepath + ".tmp"
        try:
            self._rate_limit(is_download=True)
            resp = self.session.get(url, stream=True, timeout=30)
            resp.raise_for_status()

            with open(tmp_filepath, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    f.write(chunk)

            os.replace(tmp_filepath, filepath)

            with self._download_lock:
                self._download_count += 1

            return True

        except Exception as e:
            logger.warning("[%s] Download failed: %s", self.platform_name, e)
            if os.path.exists(tmp_filepath):
                os.remove(tmp_filepath)
            return False

    def _download_single_image(
        self, photo: Dict, total_images: int, save_dir: Path
    ) -> Tuple[Optional[str], bool]:
        """
        Download one image (designed for thread-pool usage).

        Returns:
            (file_path_or_None, is_new_download)
        """
        photo_id = self.get_photo_id(photo)
        image_url = self.get_download_url(photo)
        filename = f"{photo_id}.jpg"
        filepath = str(save_dir / filename)

        # Skip if already on disk
        if os.path.exists(filepath):
            logger.debug("[%s] Skip existing: %s", self.platform_name, filename)
            return filepath, False

        if self.download_image(image_url, filepath):
            with self._download_lock:
                current = self._download_count
            logger.info("[%s] [%d/%d] Downloaded: %s",
                        self.platform_name, current, total_images, filename)
            return filepath, True

        return None, False

    # ------------------------------------------------------------------ #
    #  Common: concurrent batch download helper                           #
    # ------------------------------------------------------------------ #

    def _run_concurrent_download(
        self,
        photos: List[Dict],
        total_images: int,
        save_dir: Path,
        downloaded_ids: set,
        page: int,
    ) -> Tuple[int, List[str], int]:
        """
        Download a list of photos concurrently.

        Returns:
            (new_downloaded, file_paths, duplicates)
        """
        downloaded = 0
        files: List[str] = []
        duplicates = 0

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {
                executor.submit(
                    self._download_single_image, photo, total_images, save_dir
                ): photo
                for photo in photos
            }

            for future in as_completed(futures):
                photo = futures[future]
                photo_id = self.get_photo_id(photo)
                try:
                    filepath, is_new = future.result()
                    if filepath:
                        downloaded_ids.add(photo_id)
                        files.append(filepath)
                        if is_new:
                            downloaded += 1
                        else:
                            duplicates += 1
                except Exception as e:
                    logger.error("[%s] Download exception: %s",
                                 self.platform_name, e)

        return downloaded, files, duplicates

    def _run_serial_download(
        self,
        photos: List[Dict],
        total_images: int,
        save_dir: Path,
        downloaded_ids: set,
        current_downloaded: int,
        size: str = None,
    ) -> Tuple[int, List[str], int]:
        """
        Download a list of photos serially.

        Returns:
            (new_downloaded, file_paths, duplicates)
        """
        downloaded = 0
        files: List[str] = []
        duplicates = 0

        for photo in photos:
            if current_downloaded + downloaded >= total_images:
                break

            photo_id = self.get_photo_id(photo)
            image_url = self.get_download_url(photo, size)
            filename = f"{photo_id}.jpg"
            filepath = str(save_dir / filename)

            if os.path.exists(filepath):
                logger.debug("[%s] Skip: %s (exists)", self.platform_name, filename)
                downloaded_ids.add(photo_id)
                files.append(filepath)
                duplicates += 1
                continue

            logger.info("[%s] [%d/%d] Download: %s",
                        self.platform_name,
                        current_downloaded + downloaded + 1,
                        total_images, filename)

            if self.download_image(image_url, filepath):
                downloaded_ids.add(photo_id)
                downloaded += 1
                files.append(filepath)

            time.sleep(0.1)

        return downloaded, files, duplicates

    # ------------------------------------------------------------------ #
    #  Common: progress update helpers                                    #
    # ------------------------------------------------------------------ #

    def _update_progress(self, downloaded_ids: set, downloaded: int, page: int) -> None:
        """Update in-memory progress dict and flush to disk."""
        self.progress["downloaded_ids"] = list(downloaded_ids)
        self.progress["total_downloaded"] = downloaded
        self.progress["page"] = page
        self.progress["last_update"] = datetime.now().isoformat()
        self._save_progress()

    def _reset_progress_for_query(self, query: str) -> None:
        """Reset progress when the search query changes."""
        if self.progress.get("query") != query:
            self.progress = {
                "query": query,
                "page": 1,
                "downloaded_ids": [],
                "total_downloaded": 0,
                "last_update": None,
            }

    def _cleanup_progress_on_complete(self, total_images: int, downloaded: int) -> None:
        """Remove progress metadata once the target is fully reached.

        Downloaded IDs are kept in the backend (append-only history) so
        deduplication stays intact across keywords and restarts.
        """
        if downloaded >= total_images:
            get_storage().remove_platform_progress(self.platform_name)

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
