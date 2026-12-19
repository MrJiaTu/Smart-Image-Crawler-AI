"""
Smart Image Crawler Configuration
=================================

System configuration including API keys, model config, platform config, etc.
Only loads from config.env file.
"""

import os
from dataclasses import dataclass, field
from typing import Optional, List, Literal
from pathlib import Path


# ------------------------------------------------------------------ #
#  Force-load config from config.env file                              #
# ------------------------------------------------------------------ #

def _load_config_file():
    """Load configuration from config.env file."""
    config_path = Path("config.env")
    if not config_path.exists():
        raise FileNotFoundError(
            "Config file config.env not found, "
            "please create it based on config_example.env"
        )

    try:
        from dotenv import load_dotenv
        load_dotenv(config_path)
        print(f"Loaded config file: {config_path}")
    except ImportError:
        # If python-dotenv is not installed, manually parse .env file
        print("python-dotenv not installed, using manual config file parsing")
        _parse_env_file(config_path)


def _parse_env_file(file_path: Path):
    """Manually parse .env file into os.environ."""
    with open(file_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' in line:
                key, value = line.split('=', 1)
                key = key.strip()
                value = value.strip()
                # Strip surrounding quotes
                if (value.startswith('"') and value.endswith('"')) or \
                   (value.startswith("'") and value.endswith("'")):
                    value = value[1:-1]
                os.environ[key] = value


# Load config file at import time
_load_config_file()


# ------------------------------------------------------------------ #
#  Dataclass configurations                                           #
# ------------------------------------------------------------------ #

@dataclass
class UnsplashConfig:
    """Unsplash platform configuration."""
    access_key: str = ""
    access_keys: Optional[List[str]] = field(default=None)
    per_page: int = 30
    download_size: Literal["raw", "full", "regular", "small"] = "raw"
    orientation: Optional[Literal["landscape", "portrait", "squarish"]] = None

    # Rate limit (per key)
    max_requests_per_hour: int = 48
    request_interval: float = 1.5
    download_interval: float = 0.5
    max_concurrent: int = 2


@dataclass
class PixelConfig:
    """Pexels (Pixel) platform configuration."""
    api_key: str = ""
    per_page: int = 15
    download_size: Literal["original", "large2x", "large", "medium", "small"] = "original"
    orientation: Optional[Literal["landscape", "portrait", "square"]] = None

    # Rate limit
    max_requests_per_hour: int = 190
    request_interval: float = 0.5
    download_interval: float = 0.2
    max_concurrent: int = 5

    # Backup file for filtering already-downloaded IDs
    backup_file: str = ""


@dataclass
class LLMConfig:
    """LLM (Large Language Model) configuration."""
    # Doubao API (multimodal: handles both text and images)
    doubao_api_key: str = ""
    doubao_api_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    doubao_model: str = "doubao-1-5-pro-32k-250115"

    # DeepSeek API
    deepseek_api_key: str = ""
    deepseek_api_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"

    # LM Studio local model
    lmstudio_api_url: str = "http://localhost:1234/v1"
    lmstudio_model: str = "local-model"

    # Default model routing
    default_keyword_model: Literal["doubao", "deepseek"] = "doubao"
    # Image evaluation: lmstudio = local model, doubao = external multimodal model
    default_evaluation_model: Literal["lmstudio", "doubao"] = "lmstudio"


@dataclass
class SystemConfig:
    """System-wide configuration."""
    # Directory paths
    output_dir: str = "./image_downloads"
    docs_dir: str = "./docs"
    knowledge_base_dir: str = "./knowledge_base"

    # Platform selection ('all' or comma-separated: unsplash,pexels)
    enabled_platforms: str = "all"

    # Download targets
    total_images: int = 100
    images_per_category: int = 25
    images_per_keyword: int = 500
    max_used_keywords: int = 200

    # Quality assessment
    sample_ratio: float = 0.1
    min_quality_score: float = 6.0
    auto_delete: bool = False
    enable_quarantine: bool = True
    eval_max_retries: int = 2
    # Full review gate: allow one-shot "review all" / per-category full
    # review directives. When False those directives are rejected and only
    # SAMPLE_RATIO sampling review runs (full review is very slow on large
    # image libraries)
    enable_full_review: bool = False
    eval_max_pixels: int = 1800
    eval_max_concurrent: int = 3
    review_queue_capacity: int = 32
    # Max output tokens per image evaluation: the evaluation JSON contains
    # long text fields (comments/image_content); too small a value truncates
    # the output, breaks JSON parsing and requires a retry
    eval_max_tokens: int = 1500

    # Reference image analysis (docs directory)
    ref_image_max_pixels: int = 1024
    ref_image_max_concurrent: int = 4

    # Keyword management
    keywords_per_expansion: int = 5
    max_iterations: int = 10
    duplicate_rate_threshold: float = 0.5

    # File names
    progress_filename: str = ".progress.json"
    knowledge_filename: str = "knowledge_base.json"
    memory_filename: str = "memory_base.json"

    # Data storage backend for crawler records & all persisted data
    # Options: json (default, file-based), sqlite (single database file)
    storage_backend: str = "json"
    # SQLite database file (used only when storage_backend == "sqlite");
    # empty means OUTPUT_DIR/crawler_data.db
    storage_sqlite_file: str = ""

    # --- Magic numbers extracted from codebase ---
    iteration_pause_seconds: float = 2.0
    page_search_pause_seconds: float = 0.5
    serial_download_interval: float = 0.1
    early_duplicate_check_limit: int = 10
    page_duplicate_rate_threshold: float = 0.8
    max_web_review_count: int = 50
    progress_save_interval_keywords: int = 3
    # When the pending low-quality review queue reaches this size during
    # the download loop, deletions are flushed immediately instead of
    # waiting for the loop to exit
    pending_review_flush_threshold: int = 100

    # Web UI master switch: controls all frontend pages (live console
    # and web review); ENABLE_LIVE_CONSOLE is a finer-grained sub-switch
    enable_web_ui: bool = True

    # Live console (resident human-in-the-loop channel)
    enable_live_console: bool = True
    live_console_port: int = 5000


# Global config singletons
CONFIG = SystemConfig()
UNSPLASH_CONFIG = UnsplashConfig()
PIXEL_CONFIG = PixelConfig()
LLM_CONFIG = LLMConfig()


# ------------------------------------------------------------------ #
#  Environment variable helpers                                      #
# ------------------------------------------------------------------ #

def _get_env_int(key: str, default: int) -> int:
    """Get integer value from environment variable."""
    value = os.getenv(key)
    if value:
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _get_env_float(key: str, default: float) -> float:
    """Get float value from environment variable."""
    value = os.getenv(key)
    if value:
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _get_env_bool(key: str, default: bool) -> bool:
    """Get boolean value from environment variable."""
    value = os.getenv(key)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def load_config_from_env():
    """Load config values from environment variables (already set by _load_config_file)."""
    # --- Platform config ---
    raw_keys = os.getenv("UNSPLASH_ACCESS_KEY", "")
    if raw_keys:
        UNSPLASH_CONFIG.access_keys = [
            k.strip() for k in raw_keys.split(",") if k.strip()
        ]
        UNSPLASH_CONFIG.access_key = (
            UNSPLASH_CONFIG.access_keys[0] if UNSPLASH_CONFIG.access_keys else ""
        )
    UNSPLASH_CONFIG.download_size = os.getenv(
        "UNSPLASH_DOWNLOAD_SIZE", UNSPLASH_CONFIG.download_size
    )
    UNSPLASH_CONFIG.max_requests_per_hour = _get_env_int(
        "UNSPLASH_MAX_REQUESTS_PER_HOUR", UNSPLASH_CONFIG.max_requests_per_hour
    )
    UNSPLASH_CONFIG.request_interval = _get_env_float(
        "UNSPLASH_REQUEST_INTERVAL", UNSPLASH_CONFIG.request_interval
    )
    UNSPLASH_CONFIG.download_interval = _get_env_float(
        "UNSPLASH_DOWNLOAD_INTERVAL", UNSPLASH_CONFIG.download_interval
    )
    UNSPLASH_CONFIG.max_concurrent = _get_env_int(
        "UNSPLASH_MAX_CONCURRENT", UNSPLASH_CONFIG.max_concurrent
    )

    PIXEL_CONFIG.api_key = os.getenv("PEXELS_API_KEY", PIXEL_CONFIG.api_key)
    PIXEL_CONFIG.download_size = os.getenv(
        "PEXELS_DOWNLOAD_SIZE", PIXEL_CONFIG.download_size
    )
    PIXEL_CONFIG.max_requests_per_hour = _get_env_int(
        "PEXELS_MAX_REQUESTS_PER_HOUR", PIXEL_CONFIG.max_requests_per_hour
    )
    PIXEL_CONFIG.request_interval = _get_env_float(
        "PEXELS_REQUEST_INTERVAL", PIXEL_CONFIG.request_interval
    )
    PIXEL_CONFIG.download_interval = _get_env_float(
        "PEXELS_DOWNLOAD_INTERVAL", PIXEL_CONFIG.download_interval
    )
    PIXEL_CONFIG.max_concurrent = _get_env_int(
        "PEXELS_MAX_CONCURRENT", PIXEL_CONFIG.max_concurrent
    )
    PIXEL_CONFIG.backup_file = os.getenv(
        "PEXELS_BACKUP_FILE", PIXEL_CONFIG.backup_file
    )

    # --- LLM API config ---
    LLM_CONFIG.doubao_api_key = os.getenv("DOUBAO_API_KEY", LLM_CONFIG.doubao_api_key)
    LLM_CONFIG.doubao_api_url = os.getenv("DOUBAO_API_URL", LLM_CONFIG.doubao_api_url)
    LLM_CONFIG.doubao_model = os.getenv("DOUBAO_MODEL", LLM_CONFIG.doubao_model)
    LLM_CONFIG.deepseek_api_key = os.getenv("DEEPSEEK_API_KEY", LLM_CONFIG.deepseek_api_key)
    LLM_CONFIG.deepseek_api_url = os.getenv("DEEPSEEK_API_URL", LLM_CONFIG.deepseek_api_url)
    LLM_CONFIG.deepseek_model = os.getenv("DEEPSEEK_MODEL", LLM_CONFIG.deepseek_model)
    LLM_CONFIG.lmstudio_api_url = os.getenv("LMSTUDIO_API_URL", LLM_CONFIG.lmstudio_api_url)
    LLM_CONFIG.lmstudio_model = os.getenv("LMSTUDIO_MODEL", LLM_CONFIG.lmstudio_model)
    LLM_CONFIG.default_keyword_model = os.getenv(
        "DEFAULT_KEYWORD_MODEL", LLM_CONFIG.default_keyword_model
    )
    eval_model = os.getenv(
        "DEFAULT_EVALUATION_MODEL", LLM_CONFIG.default_evaluation_model
    ).strip().lower()
    if eval_model not in ("lmstudio", "doubao"):
        print(
            f"Warning: invalid DEFAULT_EVALUATION_MODEL '{eval_model}', "
            f"falling back to '{LLM_CONFIG.default_evaluation_model}'"
        )
    else:
        LLM_CONFIG.default_evaluation_model = eval_model

    # --- System config ---
    CONFIG.output_dir = os.getenv("OUTPUT_DIR", CONFIG.output_dir)
    CONFIG.docs_dir = os.getenv("DOCS_DIR", CONFIG.docs_dir)
    CONFIG.enabled_platforms = os.getenv("ENABLED_PLATFORMS", CONFIG.enabled_platforms)
    CONFIG.total_images = _get_env_int("TOTAL_IMAGES", CONFIG.total_images)
    CONFIG.images_per_category = _get_env_int("IMAGES_PER_CATEGORY", CONFIG.images_per_category)
    CONFIG.images_per_keyword = _get_env_int("IMAGES_PER_KEYWORD", CONFIG.images_per_keyword)
    CONFIG.max_used_keywords = _get_env_int("MAX_USED_KEYWORDS", CONFIG.max_used_keywords)
    CONFIG.sample_ratio = _get_env_float("SAMPLE_RATIO", CONFIG.sample_ratio)
    CONFIG.min_quality_score = _get_env_float("MIN_QUALITY_SCORE", CONFIG.min_quality_score)
    CONFIG.auto_delete = _get_env_bool("AUTO_DELETE", CONFIG.auto_delete)
    CONFIG.enable_quarantine = _get_env_bool("ENABLE_QUARANTINE", CONFIG.enable_quarantine)
    CONFIG.eval_max_retries = max(0, _get_env_int("EVAL_MAX_RETRIES", CONFIG.eval_max_retries))
    CONFIG.enable_full_review = _get_env_bool(
        "ENABLE_FULL_REVIEW", CONFIG.enable_full_review
    )
    CONFIG.keywords_per_expansion = _get_env_int("KEYWORDS_PER_EXPANSION", CONFIG.keywords_per_expansion)
    CONFIG.max_iterations = _get_env_int("MAX_ITERATIONS", CONFIG.max_iterations)
    CONFIG.duplicate_rate_threshold = _get_env_float("DUPLICATE_RATE_THRESHOLD", CONFIG.duplicate_rate_threshold)
    CONFIG.eval_max_pixels = _get_env_int("EVAL_MAX_PIXELS", CONFIG.eval_max_pixels)
    CONFIG.eval_max_concurrent = _get_env_int("EVAL_MAX_CONCURRENT", CONFIG.eval_max_concurrent)
    CONFIG.review_queue_capacity = max(
        1, _get_env_int("REVIEW_QUEUE_CAPACITY", CONFIG.review_queue_capacity)
    )
    CONFIG.eval_max_tokens = _get_env_int("EVAL_MAX_TOKENS", CONFIG.eval_max_tokens)
    CONFIG.pending_review_flush_threshold = _get_env_int(
        "PENDING_REVIEW_FLUSH_THRESHOLD",
        CONFIG.pending_review_flush_threshold,
    )
    CONFIG.ref_image_max_pixels = _get_env_int(
        "REF_IMAGE_MAX_PIXELS", CONFIG.ref_image_max_pixels
    )
    CONFIG.ref_image_max_concurrent = _get_env_int(
        "REF_IMAGE_MAX_CONCURRENT", CONFIG.ref_image_max_concurrent
    )

    # --- Data storage ---
    storage_backend = os.getenv(
        "STORAGE_BACKEND", CONFIG.storage_backend
    ).strip().lower()
    if storage_backend not in ("json", "sqlite"):
        print(
            f"Warning: invalid STORAGE_BACKEND '{storage_backend}', "
            f"falling back to '{CONFIG.storage_backend}'"
        )
    else:
        CONFIG.storage_backend = storage_backend
    CONFIG.storage_sqlite_file = os.getenv(
        "STORAGE_SQLITE_FILE", CONFIG.storage_sqlite_file
    ).strip()

    # --- Web UI ---
    CONFIG.enable_web_ui = _get_env_bool(
        "ENABLE_WEB_UI", CONFIG.enable_web_ui
    )
    CONFIG.enable_live_console = _get_env_bool(
        "ENABLE_LIVE_CONSOLE", CONFIG.enable_live_console
    )
    CONFIG.live_console_port = _get_env_int(
        "LIVE_CONSOLE_PORT", CONFIG.live_console_port
    )


# Load environment variables on startup
load_config_from_env()


# ------------------------------------------------------------------ #
#  Platform helpers                                                    #
# ------------------------------------------------------------------ #

def get_enabled_platforms() -> list:
    """
    Get list of enabled platform names.

    Returns:
        list: Enabled platform identifiers.
    """
    from platform_downloaders import PlatformDownloaderFactory

    available_platforms = PlatformDownloaderFactory.get_available_platforms()

    if CONFIG.enabled_platforms.lower() == "all":
        return available_platforms

    enabled = [p.strip().lower() for p in CONFIG.enabled_platforms.split(",")]

    # Handle aliases
    platform_aliases = {"pixel": "pexels"}
    enabled = [platform_aliases.get(p, p) for p in enabled]

    # Only return platforms that are both enabled and available
    result = [p for p in enabled if p in available_platforms]

    if not result:
        print(
            f"Warning: Configured platforms '{CONFIG.enabled_platforms}' "
            f"are not available. Available: {available_platforms}"
        )

    return result
