"""
Smart Image Crawler — Entry Point
===================================

Usage:
    python main.py [options]

Options:
    --resume            Resume previous task
    --total-images N    Target download count
    --output-dir DIR    Output directory
    --docs-dir DIR      Documents directory
    --batch-size N      Batch download size
    --help              Show help message
"""

import sys
import os

# Ensure current directory is on the Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from logger_config import setup_logging, get_logger
from main_controller import main
from config import CONFIG, get_enabled_platforms
from platform_downloaders import PlatformDownloaderFactory

# Initialise logging
logger = get_logger(__name__)

if __name__ == "__main__":
    setup_logging(
        log_level="INFO",
        log_dir="./log",
        enable_console=True,
        enable_file=True,
    )

    logger.info("=" * 60)
    logger.info("Smart Image Crawler")
    logger.info("=" * 60)
    logger.info("Features:")
    logger.info("  1. Auto-expand search keywords from document requirements")
    logger.info("  2. Multi-platform image download (Unsplash, Pexels/Pixel)")
    logger.info("  3. LLM-based keyword expansion and image quality evaluation")
    logger.info("  4. Stratified random sampling for quality assessment")
    logger.info("  5. Knowledge base and memory base feedback mechanism")
    logger.info("  6. Intelligent iterative search strategy optimisation")
    logger.info("=" * 60)

    # Display platform configuration
    available = PlatformDownloaderFactory.get_available_platforms()
    enabled = get_enabled_platforms()
    logger.info("Platform configuration:")
    logger.info("  Config: ENABLED_PLATFORMS=%s", CONFIG.enabled_platforms)
    logger.info("  Available: %s", ", ".join(available) if available else "None")
    logger.info("  Enabled: %s", ", ".join(enabled) if enabled else "None")
    logger.info("=" * 60)

    main()
