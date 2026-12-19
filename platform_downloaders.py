"""
Multi-Platform Downloader Manager
===================================

Unified interface for Unsplash and Pexels platform downloaders.
"""

import logging
from typing import List, Dict, Tuple
from pathlib import Path

from config import CONFIG, UNSPLASH_CONFIG, PIXEL_CONFIG
from unsplash_downloader import UnsplashDownloader
from pexels_downloader import PexelsDownloader

logger = logging.getLogger(__name__)


class PlatformDownloaderFactory:
    """Factory for creating / caching platform downloader instances."""

    _downloaders: Dict[str, object] = {}

    @classmethod
    def get_downloader(cls, platform: str, output_dir: str = None):
        """
        Get a platform downloader instance.

        Args:
            platform: Platform name ('unsplash', 'pexels', 'pixel').
            output_dir: Output directory for downloads.

        Returns:
            Platform downloader instance.
        """
        platform = platform.lower()
        if platform == "pixel":
            platform = "pexels"

        cache_key = f"{platform}_{output_dir}"

        if cache_key not in cls._downloaders:
            if platform == "unsplash":
                cls._downloaders[cache_key] = UnsplashDownloader(output_dir)
            elif platform == "pexels":
                cls._downloaders[cache_key] = PexelsDownloader(output_dir)
            else:
                raise ValueError(
                    f"Unsupported platform: {platform}. "
                    f"Supported: unsplash, pexels, pixel"
                )

        return cls._downloaders[cache_key]

    @classmethod
    def get_available_platforms(cls) -> List[str]:
        """Return list of platforms with valid API keys configured."""
        available: List[str] = []
        if UNSPLASH_CONFIG.access_key:
            available.append("unsplash")
        if PIXEL_CONFIG.api_key:
            available.append("pexels")
        return available


class MultiPlatformDownloader:
    """Facade that coordinates multiple platform downloaders."""

    def __init__(self, output_dir: str = None):
        self.output_dir = output_dir or CONFIG.output_dir
        self.downloaders: Dict[str, object] = {}

    def get_downloader(self, platform: str):
        """Get (or create) a downloader for the given platform."""
        if platform not in self.downloaders:
            self.downloaders[platform] = PlatformDownloaderFactory.get_downloader(
                platform, self.output_dir
            )
        return self.downloaders[platform]

    def select_search_platform(self, platforms: List[str], offset: int) -> str:
        """Prefer a ready platform, then one with quota but a pacing delay."""
        if len(platforms) == 1:
            return platforms[0]
        ordered = platforms[offset:] + platforms[:offset]
        paced = None
        for name in ordered:
            downloader = self.get_downloader(name)
            if downloader.get_hourly_requests_remaining(ready_only=True):
                return name
            if paced is None and downloader.get_hourly_requests_remaining():
                paced = name
        # When all are limited, the selected downloader enforces the cooldown.
        return paced or ordered[0]

    def download_from_platform(
        self, platform: str, query: str, total_images: int,
        category: str = None, **kwargs,
    ) -> Tuple[int, List[str], int, int]:
        """
        Download images from a single platform.

        Returns:
            (download_count, file_paths, duplicate_count, total_searched)
        """
        downloader = self.get_downloader(platform)
        return downloader.download_batch(
            query, total_images, category=category, **kwargs
        )

    def download_from_multiple_platforms(
        self, query: str, total_images: int,
        platforms: List[str] = None, category: str = None, **kwargs,
    ) -> Dict[str, Tuple[int, List[str]]]:
        """
        Download images from multiple platforms sequentially.

        Returns:
            Dict mapping platform name to (download_count, file_paths).
        """
        if platforms is None:
            platforms = PlatformDownloaderFactory.get_available_platforms()

        results: Dict[str, Tuple[int, List[str]]] = {}
        images_per_platform = total_images // len(platforms) if platforms else 0
        remaining_images = total_images % len(platforms) if platforms else 0

        for i, platform in enumerate(platforms):
            platform_images = images_per_platform + (1 if i < remaining_images else 0)
            logger.info("=== Downloading %d images from %s ===",
                        platform_images, platform)
            try:
                downloaded, files, _, _ = self.download_from_platform(
                    platform, query, platform_images, category=category, **kwargs
                )
                results[platform] = (downloaded, files)
            except Exception as e:
                logger.error("[%s] Download failed: %s", platform, e)
                results[platform] = (0, [])

        return results

    def get_total_downloaded(self) -> int:
        """Count total image files across all category subdirectories."""
        image_exts = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}
        total = 0
        output_path = Path(self.output_dir)
        if not output_path.exists():
            return 0

        for file_path in output_path.rglob('*'):
            if (file_path.is_file()
                    and file_path.suffix.lower() in image_exts
                    and not any(part.startswith(".") for part in file_path.relative_to(output_path).parts)
                    and not file_path.name.endswith('.tmp')):
                total += 1

        return total


# ------------------------------------------------------------------ #
#  Convenience functions                                               #
# ------------------------------------------------------------------ #

def download_from_unsplash(
    query: str, total_images: int, output_dir: str = None, **kwargs,
) -> Tuple[int, List[str], int, int]:
    """Download images from Unsplash."""
    downloader = UnsplashDownloader(output_dir)
    return downloader.download_batch(query, total_images, **kwargs)


def download_from_pexels(
    query: str, total_images: int, output_dir: str = None, **kwargs,
) -> Tuple[int, List[str], int, int]:
    """Download images from Pexels."""
    downloader = PexelsDownloader(output_dir)
    return downloader.download_batch(query, total_images, **kwargs)


def download_from_pixel(
    query: str, total_images: int, output_dir: str = None, **kwargs,
) -> Tuple[int, List[str], int, int]:
    """Download images from Pixel (alias for Pexels)."""
    return download_from_pexels(query, total_images, output_dir, **kwargs)
