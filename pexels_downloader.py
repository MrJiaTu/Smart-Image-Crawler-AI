"""
Pexels Platform Downloader
===========================

Downloads images from Pexels API.
Supports sliding-window hourly rate limiting and backup-ID filtering.
"""

import json
import logging
from typing import List, Dict, Tuple
from pathlib import Path

from config import CONFIG, PIXEL_CONFIG
from base_downloader import BaseDownloader

logger = logging.getLogger(__name__)


class PexelsDownloader(BaseDownloader):
    """Pexels (Pixel) platform downloader."""

    MAX_PER_PAGE = 80  # Pexels API hard limit

    def __init__(self, output_dir: str = None, max_workers: int = None):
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

    def _setup_session_headers(self) -> List[str]:
        self.session.headers.update({"User-Agent": "PicPixelAgent/1.0"})
        return [PIXEL_CONFIG.api_key.strip()]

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
    #  Search                                                             #
    # ------------------------------------------------------------------ #

    def search_photos(self, query: str, page: int, per_page: int,
                      **kwargs) -> Dict:
        """Search Pexels images with rate limiting and retry."""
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

        return self._search("https://api.pexels.com/v1/search", params)

    # ------------------------------------------------------------------ #
    #  Search results                                                     #
    # ------------------------------------------------------------------ #

    def _parse_page(self, data: Dict, per_page: int) -> Tuple[List[Dict], int]:
        total = data.get("total_results", 0)
        page_size = data.get("per_page") or per_page
        return data.get("photos", []), max(1, (total + page_size - 1) // page_size)
