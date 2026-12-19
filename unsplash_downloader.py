"""
Unsplash Platform Downloader
=============================

Downloads images from Unsplash API.
Supports multi-key rotation and sliding-window hourly rate limiting.
"""

import logging
from typing import List, Dict, Tuple

from config import CONFIG, UNSPLASH_CONFIG
from base_downloader import BaseDownloader

logger = logging.getLogger(__name__)


class UnsplashDownloader(BaseDownloader):
    """Unsplash platform downloader with multi-key rotation."""

    MAX_PER_PAGE = 30  # Unsplash API hard limit

    def __init__(self, output_dir: str = None, max_workers: int = None):
        super().__init__(
            output_dir=output_dir or CONFIG.output_dir,
            max_workers=max_workers or UNSPLASH_CONFIG.max_concurrent,
            request_interval=UNSPLASH_CONFIG.request_interval,
            download_interval=UNSPLASH_CONFIG.download_interval,
            max_requests_per_hour=UNSPLASH_CONFIG.max_requests_per_hour,
            max_concurrent=UNSPLASH_CONFIG.max_concurrent,
        )

        # Pace each key separately while honoring the global request interval.
        if self.max_requests_per_hour > 0:
            self.min_key_interval = 3600 / self.max_requests_per_hour
        logger.info("[Unsplash] %d API key(s), per-key interval=%.1fs",
                    len(self._keys), self.min_key_interval)

    # ------------------------------------------------------------------ #
    #  BaseDownloader abstract interface                                  #
    # ------------------------------------------------------------------ #

    @property
    def platform_name(self) -> str:
        return "unsplash"

    def _setup_session_headers(self) -> List[str]:
        self.session.headers.update({
            "Accept-Version": "v1",
            "User-Agent": "PicPixelAgent/1.0",
        })
        keys = UNSPLASH_CONFIG.access_keys or [UNSPLASH_CONFIG.access_key]
        return [f"Client-ID {k.strip()}" for k in keys if k.strip()]

    def get_download_url(self, photo: Dict, size: str = None) -> str:
        urls = photo.get("urls", {})
        size = size or UNSPLASH_CONFIG.download_size
        return urls.get(size, urls.get("full", ""))

    def get_photo_id(self, photo: Dict) -> str:
        return photo.get("id", "")

    def get_photo_description(self, photo: Dict) -> str:
        return photo.get("description") or photo.get("alt_description") or "unsplash"

    # ------------------------------------------------------------------ #
    #  Search                                                             #
    # ------------------------------------------------------------------ #

    def search_photos(self, query: str, page: int, per_page: int,
                      **kwargs) -> Dict:
        """Search Unsplash images with rate limiting and retry."""
        params = {"query": query, "page": page, "per_page": per_page}
        if kwargs.get("orientation"):
            params["orientation"] = kwargs["orientation"]

        return self._search("https://api.unsplash.com/search/photos", params)

    # ------------------------------------------------------------------ #
    #  Search results                                                     #
    # ------------------------------------------------------------------ #

    def _parse_page(self, data: Dict, per_page: int) -> Tuple[List[Dict], int]:
        return data.get("results", []), data.get("total_pages", 1)
