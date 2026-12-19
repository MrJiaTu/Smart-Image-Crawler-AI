"""
Smart Image Crawler — Main Controller (Refactored)
===================================================

Coordinates document parsing, keyword expansion, image downloading,
quality evaluation and feedback loop.
Uses sub-modules for separation of concerns.
"""

import os
import hashlib
import traceback
import logging
from typing import List, Dict, Tuple, Optional
from pathlib import Path
from datetime import datetime
import threading
from threading import Lock, Event

from config import CONFIG, UNSPLASH_CONFIG, PIXEL_CONFIG, LLM_CONFIG, get_enabled_platforms
from document_parser import DocumentParser
from platform_downloaders import MultiPlatformDownloader, PlatformDownloaderFactory
from image_evaluator import (
    ImageQualityEvaluator, is_valid_evaluation, is_pending_low_quality,
    DEFAULT_REQUIREMENT_CRITERIA,
)
from knowledge_base import KnowledgeBase, MemoryBase
from feedback_loop import FeedbackLoop, run_feedback_iteration
from id_collector import IDCollector, CategoryProgress

# Sub-modules
from progress_manager import (
    ProgressManager,
    find_ghost_categories,
    scan_category_dirs,
)
from keyword_manager import KeywordManager
from review_orchestrator import ReviewOrchestrator
from review_pipeline import ReviewPipeline

# Live human-in-the-loop channel
from live_channel import LiveChannel
from live_directive import control_action, parse_directive, DirectiveApplier
from live_console import LiveConsole, FLASK_AVAILABLE
from reference_pool import ReferencePool

logger = logging.getLogger(__name__)


class SmartImageCrawler:
    """Smart image crawler orchestrator."""

    def __init__(self, config_overrides: Dict = None):
        """
        Initialise the crawler.

        Args:
            config_overrides: Optional dict to override default config values.
        """
        self._cli_total = (config_overrides or {}).get("total_images")
        if config_overrides:
            self._apply_config_overrides(config_overrides)

        self._init_directories()

        # Core modules
        self.document_parser = DocumentParser(CONFIG.docs_dir)
        self.downloader = MultiPlatformDownloader(CONFIG.output_dir)
        self.evaluator = ImageQualityEvaluator(CONFIG.output_dir)
        self.knowledge_base = KnowledgeBase(CONFIG.knowledge_base_dir)
        self.memory_base = MemoryBase(CONFIG.knowledge_base_dir)
        self.feedback_loop = FeedbackLoop(
            self.knowledge_base, self.memory_base, self.evaluator
        )

        # ID collector
        self.id_collector = IDCollector(CONFIG.output_dir)
        self.category_progress = CategoryProgress(
            self.id_collector, CONFIG.images_per_category
        )

        # Sub-modules
        self.progress_manager = ProgressManager(CONFIG.output_dir)
        self.progress_manager.total_override = self._cli_total
        self.keyword_manager = KeywordManager(self.feedback_loop)
        self.review_orchestrator = ReviewOrchestrator(self.evaluator)

        # Reference pool: human-approved images as evaluation anchors
        self.reference_pool = ReferencePool(CONFIG.output_dir)
        self.evaluator.reference_pool = self.reference_pool

        # Concurrency locks
        self._id_lock = Lock()
        self._progress_lock = Lock()

        # Runtime state
        self._init_state()

        # Live channel: resident console + instruction inbox
        self.live_channel = LiveChannel(CONFIG.knowledge_base_dir)
        self.directive_applier = DirectiveApplier(self)
        self.evaluator.should_stop = self._download_should_stop
        self.live_console = None
        if CONFIG.enable_web_ui and CONFIG.enable_live_console \
                and FLASK_AVAILABLE:
            try:
                self.live_console = LiveConsole(
                    self.live_channel, lambda: self,
                    port=CONFIG.live_console_port,
                )
                if not self.live_console.start():
                    self.live_console = None
            except Exception as e:
                self.live_console = None
                logger.warning("Live console unavailable: %s", e)
        elif CONFIG.enable_live_console and not FLASK_AVAILABLE:
            logger.warning("Live console disabled: Flask not installed")
        elif not CONFIG.enable_web_ui:
            logger.info("Web UI disabled (ENABLE_WEB_UI=false), "
                        "live console not started")

        logger.info("=" * 60)
        logger.info("Smart Image Crawler initialised")
        logger.info("=" * 60)
        logger.info("Output dir: %s", CONFIG.output_dir)
        logger.info("Docs dir: %s", CONFIG.docs_dir)
        logger.info("Configured defaults: %d total / %d per category",
                    CONFIG.total_images, CONFIG.images_per_category)
        logger.info("Platforms: %s",
                    PlatformDownloaderFactory.get_available_platforms())
        logger.info("=" * 60)

    def _init_state(self):
        """Reset all runtime state."""
        self.current_iteration = 0
        self.keyword_mapping: Dict[str, List[str]] = {}
        self.categories: Dict[str, List[str]] = {}
        self.global_downloaded_ids: set = set()
        self.category_downloaded_ids: Dict[str, set] = {}
        self.effectiveness_history: List[Dict] = []
        self._current_keywords: List[str] = []
        self._is_resumed: bool = False

        # Live-channel control state
        self._stop_requested: bool = False
        self._pause_event: Event = Event()
        self._pause_event.set()  # not paused by default
        self._deferred_actions: List[Dict] = []
        self.live_directive_log: List[Dict] = []
        # Requirement-understanding human review session: waits for a
        # submission from either the terminal or the web console
        self._understanding_review: Optional[Dict] = None

        # Review scope routing: defaults to sampling by config.env SAMPLE_RATIO;
        # set to "all" when the page issues a "review all" directive, then
        # automatically falls back after one full review
        self.review_scope: str = "sample"
        # Targeted category review: when non-empty, the one-shot full review
        # covers only that category directory; cleared after completion
        self.review_category: Optional[str] = None

    def _apply_config_overrides(self, overrides: Dict):
        """Apply config overrides to global config objects."""
        for key, value in overrides.items():
            if hasattr(CONFIG, key):
                setattr(CONFIG, key, value)
            elif hasattr(UNSPLASH_CONFIG, key):
                setattr(UNSPLASH_CONFIG, key, value)
            elif hasattr(PIXEL_CONFIG, key):
                setattr(PIXEL_CONFIG, key, value)
            elif hasattr(LLM_CONFIG, key):
                setattr(LLM_CONFIG, key, value)

    def _init_directories(self):
        """Ensure required directories exist."""
        for d in [CONFIG.output_dir, CONFIG.docs_dir, CONFIG.knowledge_base_dir]:
            Path(d).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    #  Requirement-change detection (cross-task pollution guard)           #
    # ------------------------------------------------------------------ #

    def _compute_docs_fingerprint(self) -> str:
        """Identify the parser's inputs by filename and content."""
        parser = self.document_parser
        docs_dir = parser.docs_dir
        files = sorted(p for p in docs_dir.glob("*") if p.is_file())
        docx = {p.stem for p in files if p.suffix.lower() == ".docx"}
        supported = parser.supported_extensions | parser.supported_image_extensions
        digest = hashlib.sha256()
        for path in files:
            suffix = path.suffix.lower()
            if suffix not in supported or path.name.startswith("."):
                continue
            # The parser extracts these from the already fingerprinted DOCX
            # after the input snapshot has been taken.
            stem, _, index = path.stem.rpartition("_img_")
            if (suffix in parser.supported_image_extensions
                    and stem in docx and index.isdecimal()):
                continue
            if path.match("requirement_understanding_????????_??????.txt"):
                continue
            digest.update(os.fsencode(path.name) + b"\0")
            with path.open("rb") as source:
                digest.update(hashlib.file_digest(source, "sha256").digest())
        return "v2:" + digest.hexdigest()

    def _detect_requirement_change(self) -> bool:
        """Compare the current input with the version this task parsed."""
        saved_fp = self.progress_manager.requirement_fingerprint
        if not saved_fp:
            logger.info("No requirement fingerprint in saved progress; re-parsing")
            return True
        current_fp = self._compute_docs_fingerprint()
        if len(saved_fp) == 32:
            # Upgrade a v1 checkpoint only if its original metadata matches.
            entries = []
            for path in sorted(self.document_parser.docs_dir.rglob("*")):
                if path.is_file() and not path.name.startswith("."):
                    st = path.stat()
                    entries.append(f"{path.name}:{st.st_size}:{int(st.st_mtime)}")
            legacy = hashlib.md5("|".join(entries).encode()).hexdigest()
            if legacy == saved_fp:
                self.progress_manager.requirement_fingerprint = current_fp
                return False
        return current_fp != saved_fp

    def _invalidate_stale_task_state(self):
        """Drop task state of the previous requirement before re-parsing.

        Keeps the historical downloaded-ID ledger intact (platform storage,
        .pexels_backup.json, category_downloaded_ids) so images from the
        previous task are never re-downloaded; only the requirement-bound
        state (categories, keywords, counts, criteria) is cleared.
        """
        pm = self.progress_manager
        pm.categories = {}
        pm.keyword_mapping = {}
        pm.effectiveness_history = []
        pm._current_keywords = []
        pm._is_resumed = False
        pm.keyword_to_category = {}
        pm.category_download_counts = {}
        pm.used_keywords = []
        pm.keyword_duplicate_rates = {}
        pm.target_overrides = {}
        pm.document_targets = {}
        pm.paused_categories = set()
        pm.paused_review_categories = set()
        pm.pending_samples = {}
        pm.feedback_pending = False
        pm.requirement_criteria = ""
        pm.requirement_fingerprint = ""
        pm.current_iteration = 0

        self.current_iteration = 0
        self.categories = {}
        self.keyword_mapping = {}
        self._current_keywords = []
        self._is_resumed = False
        self.effectiveness_history = []

        km = self.keyword_manager
        km.categories = {}
        km.keyword_to_category = {}
        km.used_keywords = []
        km.keyword_duplicate_rates = {}

        # Drop the previous task's review standard so the re-parse installs
        # the new one instead of the resume path reviving the old standard
        self.evaluator.requirement_criteria = ""

    # ------------------------------------------------------------------ #
    #  Main entry points                                                   #
    # ------------------------------------------------------------------ #

    def run(self) -> bool:
        """Run the complete smart crawling workflow."""
        logger.info("=" * 60)
        logger.info("Starting smart image crawling workflow")
        logger.info("=" * 60)

        started = False
        try:
            if (self._load_progress() and self._current_keywords
                    and not self._detect_requirement_change()):
                logger.info("Resuming from saved progress...")
                initial_keywords = self._current_keywords
            else:
                initial_keywords = self._parse_documents()

            if self._stop_requested:
                return True
            if not initial_keywords:
                logger.error("No usable task. Check the documents and parser configuration.")
                return False
            if self._should_continue_by_category()[0] and not get_enabled_platforms():
                logger.error("No enabled download platform has a configured API key.")
                return False

            started = True
            self._run_iteration_loop(initial_keywords)
            self._generate_final_report()
            return True
        except KeyboardInterrupt:
            logger.info("User interrupted")
            return False
        except Exception:
            logger.exception("Unexpected error during crawling")
            return False
        finally:
            if started:
                self._save_progress()
                logger.info("Progress saved, can resume next run.")

    def resume(self) -> bool:
        """Resume a previously saved crawling task."""
        return self.run()

    # ------------------------------------------------------------------ #
    #  Document parsing                                                    #
    # ------------------------------------------------------------------ #

    def _parse_documents(self) -> List[str]:
        """Parse documents to extract initial keywords."""
        logger.info("[Step 1] Parsing documents for initial keywords...")

        try:
            fingerprint = self._compute_docs_fingerprint()
            parsed_data = self.document_parser.parse_all_documents()
            reviewed_data = self._human_review_understanding()
            if self._stop_requested:
                return []
            if reviewed_data is not None:
                parsed_data = reviewed_data
                logger.info("Using human-corrected understanding result")

                # A requirement_description edited inside the JSON also
                # refreshes the review standard (the "二、审核标准" section
                # edit below still takes precedence when present)
                json_desc = self.document_parser.\
                    _extract_requirement_description(parsed_data)
                if json_desc:
                    self.document_parser.last_requirement_description = (
                        json_desc
                    )

                # The edited "二、审核标准" section overrides the default
                # standard derived from the understanding summary
                try:
                    criteria_edited = (
                        self.document_parser.extract_review_criteria(
                            Path(self.document_parser.last_report_path)
                        )
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to read review criteria section: %s", e,
                    )
                    criteria_edited = None
                if criteria_edited:
                    self.document_parser.last_requirement_description = (
                        criteria_edited
                    )
                    logger.info("Using human-edited review criteria")

            categories = parsed_data.get("categories")
            if not isinstance(categories, dict) or not categories:
                raise ValueError("No categories found in the requirement document")
            for name, terms in categories.items():
                if (not isinstance(name, str) or not name.strip() or name.startswith(".")
                        or "/" in name or "\\" in name or not isinstance(terms, list)
                        or not terms or any(not isinstance(k, str) or not k.strip() for k in terms)):
                    raise ValueError(f"Invalid category or keywords: {name!r}")
            initial_keywords = self.document_parser.generate_initial_keywords(parsed_data)
            requirements = parsed_data.get("requirements") or {}
            targets = {}
            for key in ("total_images", "per_category"):
                count = requirements.get(key)
                if count is None:
                    continue
                if isinstance(count, str) and count.strip().isdecimal():
                    count = int(count)
                if type(count) is not int or count <= 0:
                    raise ValueError(f"requirements.{key} must be a positive integer")
                targets[key] = count

            # Commit the new task only after successful parsing and review.
            self._invalidate_stale_task_state()
            self.knowledge_base.reset()
            self.memory_base.reset()
            self.progress_manager.document_targets = targets
            self.progress_manager.total_override = self._cli_total
            self.progress_manager.requirement_fingerprint = fingerprint
            self.evaluator.set_requirement_criteria(
                self.document_parser.last_requirement_description
            )
            self.categories = categories
            self.keyword_manager.set_categories(self.categories)
            # The freshly parsed document is authoritative: leftover folders
            # of earlier tasks must not be turned into extra categories
            self._reconcile_categories_with_dirs()
            self._init_category_counts()
            self._scan_existing_images()
            # Record current keywords before saving progress; otherwise the
            # saved current_keywords is empty and a restart cannot resume,
            # forcing documents to be re-parsed
            self._current_keywords = initial_keywords
            self._save_progress()
            logger.info("Progress saved to storage backend")

            logger.info("Parsing complete: %d initial keywords, %d categories",
                        len(initial_keywords), len(self.categories))

            if self.categories:
                logger.info("Category details:")
                for cat, kws in self.categories.items():
                    preview = ", ".join(kws[:3])
                    suffix = "..." if len(kws) > 3 else ""
                    logger.info("  - %s: %s%s", cat, preview, suffix)

            logger.info("Sample keywords:")
            for i, kw in enumerate(initial_keywords[:5], 1):
                cat = self.keyword_manager.keyword_to_category.get(
                    kw.lower(), "uncategorized"
                )
                logger.info("  %d. %s [%s]", i, kw, cat)
            if len(initial_keywords) > 5:
                logger.info("  ... and %d more", len(initial_keywords) - 5)

            return initial_keywords

        except Exception as e:
            logger.error("Document parsing failed: %s", e)
            return []

    def _human_review_understanding(self) -> Optional[Dict]:
        """
        Pause for human review of the LLM understanding report.

        Returns:
            Edited understanding dict when the user corrected the report,
            otherwise None (keep the original LLM result).
        """
        report_path = self.document_parser.last_report_path
        if not report_path or not Path(report_path).exists():
            return None

        logger.info("=" * 60)
        logger.info("需求理解报告已生成: %s", report_path)
        logger.info("三种纠正方式（可同时使用）:")
        logger.info("  1. 改写 '零、人工需求理解' 章节 → 提交后按新需求重新解析")
        logger.info("  2. 编辑 '一、LLM 理解结果' 的 JSON → 提交后直接采用")
        logger.info("  3. 编辑 '二、审核标准' → 提交后作为图片审核标准生效")
        logger.info("审核通道：Web 控制台（需求理解审核卡片）或本终端")

        # Wait for a review submission from either the terminal or the web console
        self._understanding_review = {
            "status": "pending",
            "report_path": str(report_path),
            "decision": None,
            "event": Event(),
        }
        threading.Thread(
            target=self._terminal_review_reader,
            daemon=True, name="UnderstandingReviewTerminal",
        ).start()
        while not self._understanding_review["event"].wait(timeout=0.25):
            # Only stop can bypass the initial review. Keep other commands
            # queued until the new task has been validated and installed.
            if self.live_channel.wakeup.is_set() and self.live_channel.drain_pending(
                lambda text: control_action(text) == "stop"
            ):
                self._stop_requested = True
                self._understanding_review["status"] = "cancelled"
                return None
        decision = self._understanding_review["decision"] or {"action": "skip"}
        self._understanding_review["status"] = "done"
        logger.info("Review decision received via %s: %s",
                    decision.get("source", "unknown"), decision.get("action"))

        if decision.get("action") == "skip":
            logger.info("Skipped human review, using original LLM result")
            return None

        # Report content submitted from the page: persist it first, then share
        # the same parsing flow as the terminal path
        content = decision.get("content")
        path = Path(report_path)
        if content:
            path.write_text(content, encoding="utf-8")

        # An explicit edit is authoritative. Parsing errors must propagate
        # to the task boundary rather than silently launching the old plan.
        human_text = self.document_parser.extract_human_understanding(path)
        if human_text:
            logger.info("Re-parsing human-edited requirements...")
            return self.document_parser.reparse_from_human_understanding(human_text)
        return self.document_parser.load_edited_understanding(path)

    def _terminal_review_reader(self):
        """Terminal review channel: Enter adopts the file content; 'skip' uses the original LLM result."""
        try:
            answer = input(
                "审核完成后按回车采用文件中的结果；"
                "输入 'skip' 直接使用 LLM 原始结果: "
            ).strip().lower()
        except (EOFError, OSError, KeyboardInterrupt):
            # Non-interactive terminal: hand over to the web console when it
            # is available; otherwise we cannot wait forever, so default to
            # the original LLM result
            if getattr(self, "live_console", None) is not None:
                logger.info("No interactive terminal, waiting for web review")
                return
            logger.info("No interactive terminal and no live console, "
                        "using original LLM result")
            answer = "skip"

        session = self._understanding_review
        if not session or session.get("status") != "pending":
            return  # The web side has already submitted first
        session["decision"] = {
            "action": "skip" if answer in ("skip", "s", "n", "no")
            else "accept",
            "source": "terminal",
        }
        session["event"].set()

    def submit_understanding_review(self, action: str, content: str = ""):
        """Submit the requirement-understanding review result from the web console (action: accept / skip).

        Returns True when this submission takes effect; False when the review is already done.
        """
        session = self._understanding_review
        if not session or session.get("status") != "pending":
            return False
        session["decision"] = {
            "action": action, "content": content or "", "source": "web",
        }
        session["event"].set()
        return True

    def _init_category_counts(self):
        """Initialise per-category download counts."""
        for category in self.categories:
            if category not in self.progress_manager.category_download_counts:
                self.progress_manager.category_download_counts[category] = {
                    "total": 0, "keywords": {},
                }

    def _scan_existing_images(self):
        """Scan existing directories to collect downloaded image IDs."""
        logger.info("Scanning existing image directories...")

        self._recalibrate_counts_after_deletion()
        self.category_progress.update_from_scan()

        total_existing = sum(
            d.get("total", 0)
            for d in self.progress_manager.category_download_counts.values()
        )
        if total_existing > 0:
            logger.info("Found %d existing images, %d IDs collected",
                        total_existing, len(self.global_downloaded_ids))
            logger.info(self.progress_manager.get_category_progress())

    def _prune_ghost_categories(self, disk_ids: Dict[str, set] = None) -> int:
        """Drop categories left over from an earlier task that cannot be filled.

        A ghost owns downloaded IDs but has no images on disk any more and no
        keywords of its own (it was absorbed from a leftover folder instead of
        being read from the requirement document). Restored progress brings it
        back as a 0/N task which can never reach its target: its dead keywords
        are scheduled first because they carry the largest gap, the
        per-category target gets diluted by the extra category, and the loop
        never sees all targets met.

        Documented categories are never touched: deleting the folder of a real
        requirement means "collect it again". The downloaded-ID ledger is left
        untouched either way, so already downloaded images are not fetched a
        second time.

        Args:
            disk_ids: category -> IDs found on disk (rescanned when omitted).

        Returns:
            Number of pruned categories.
        """
        pm = self.progress_manager
        km = self.keyword_manager
        if disk_ids is None:
            disk_ids = self.id_collector.get_all_category_ids()
        ghosts = find_ghost_categories(
            self.categories,
            {cat: len(ids) for cat, ids in disk_ids.items()},
            pm.category_downloaded_ids,
            extra_names=list(pm.category_download_counts),
        )
        if not ghosts:
            return 0

        dropped_keywords = 0
        for category in ghosts:
            ghost_keywords = {
                str(kw).lower()
                for kw in pm.category_download_counts.get(
                    category, {},
                ).get("keywords", {})
            }
            ghost_keywords |= {
                kw.lower() for kw, cat in km.keyword_to_category.items()
                if cat == category
            }
            ledger = pm.category_downloaded_ids.get(category) or set()

            self.categories.pop(category, None)
            pm.categories.pop(category, None)
            pm.category_download_counts.pop(category, None)
            pm.target_overrides.pop(category, None)
            pm.paused_categories.discard(category)
            pm.paused_review_categories.discard(category)
            for kw in [k for k, c in km.keyword_to_category.items()
                       if c == category]:
                del km.keyword_to_category[kw]
            km.used_keywords = [
                kw for kw in km.used_keywords
                if str(kw).lower() not in ghost_keywords
            ]
            self._current_keywords = [
                kw for kw in self._current_keywords
                if str(kw).lower() not in ghost_keywords
            ]
            stat_maps = [km.keyword_duplicate_rates]
            if pm.keyword_duplicate_rates is not km.keyword_duplicate_rates:
                stat_maps.append(pm.keyword_duplicate_rates)
            for stats in stat_maps:
                for kw in [k for k in stats
                           if str(k).lower() in ghost_keywords]:
                    del stats[kw]

            dropped_keywords += len(ghost_keywords)
            logger.info(
                "[Ghost category] Dropped '%s': no images left on disk and "
                "no keywords of its own, %d keyword(s) unscheduled, %d "
                "downloaded ID(s) kept in the dedup ledger",
                category, len(ghost_keywords), len(ledger),
            )

        # Re-sync the state the controller persists separately
        pm.categories = self.categories
        km.categories = self.categories
        pm.used_keywords = km.used_keywords
        pm.keyword_to_category = km.keyword_to_category
        pm._current_keywords = self._current_keywords
        logger.info(
            "[Ghost category] Removed %d stale categor(ies) (%d keyword(s)); "
            "%d categor(ies) left for the per-category target",
            len(ghosts), dropped_keywords,
            len(pm.category_download_counts),
        )
        return len(ghosts)

    def _reconcile_categories_with_dirs(self, add_unknown_dirs: bool = False):
        """Align LLM-generated category names with existing directory names.

        A folder that matches no category is reported and ignored: the
        requirement document (or the restored task) defines what has to be
        collected, while turning leftover folders of earlier tasks into
        categories creates work that can never be finished -- those ghost
        categories steal the highest download priority and dilute the
        per-category target. Pass add_unknown_dirs=True only when folders on
        disk are meant to define extra categories (legacy behaviour).
        """
        existing_dirs = scan_category_dirs()

        if not existing_dirs:
            return

        # A category and a keyword may be substrings of another category
        # (e.g. 猫 and 熊猫). Only reconcile a difference in letter case.
        pm = self.progress_manager
        for old_name in list(self.categories):
            new_name = existing_dirs.get(old_name.lower())
            if not new_name or new_name in self.categories:
                continue
            if (Path(CONFIG.output_dir) / old_name).is_dir():
                continue
            logger.info("[Category Alignment] %s -> %s", old_name, new_name)
            self.categories[new_name] = self.categories.pop(old_name)
            for kw, cat in self.keyword_manager.keyword_to_category.items():
                if cat == old_name:
                    self.keyword_manager.keyword_to_category[kw] = new_name
            for mapping in (pm.category_download_counts, pm.target_overrides):
                if old_name in mapping:
                    mapping[new_name] = mapping.pop(old_name)
            for paused in (pm.paused_categories, pm.paused_review_categories):
                if old_name in paused:
                    paused.remove(old_name)
                    paused.add(new_name)
            for name, (category, keyword) in pm.pending_samples.items():
                if category == old_name:
                    pm.pending_samples[name] = (new_name, keyword)
            if old_name in self.category_downloaded_ids:
                self.category_downloaded_ids.setdefault(new_name, set()).update(
                    self.category_downloaded_ids.pop(old_name)
                )

        # Report the folders that are not part of the task, then either
        # add them as empty categories (legacy) or leave them untouched
        stray = [
            dir_name for dir_name in existing_dirs.values()
            if dir_name not in self.categories
        ]
        if not stray:
            return
        logger.info(
            "[Category Alignment] %d folder(s) are not part of the task: %s",
            len(stray), ", ".join(stray[:5]),
        )
        if not add_unknown_dirs:
            logger.info("[Category Alignment] Leftover folders ignored "
                        "(not turned into categories)")
            return

        for dir_name in stray:
            logger.info("[Category Alignment] Unrecognised dir: %s (added empty)",
                        dir_name)
            self.categories[dir_name] = []

    # ------------------------------------------------------------------ #
    #  Iteration loop                                                      #
    # ------------------------------------------------------------------ #

    def _run_iteration_loop(self, initial_keywords: List[str]):
        """Run the iterative download loop.

        After the loop exits, always run the closing review first, then check
        whether deletions created a gap; if so, re-enter the same download loop
        to fill it, avoiding two nearly identical loop bodies for the "normal"
        and "post-deletion resume" cases.
        """
        logger.info("[Step 2] Starting iteration loop")
        logger.info("Category targets:\n%s", self.progress_manager.get_category_progress())
        logger.info("  Total target: %d", self.progress_manager.total_target)

        # A stopped task may already be at its download target. Finish its
        # sampled work even if no further download iterations are needed.
        pm = self.progress_manager
        if pm.pending_samples or pm.feedback_pending:
            with self._review_pipeline() as reviews:
                reviews.restore()
            if self._stop_requested:
                return
            self.feedback_loop.evaluate_and_update(self.keyword_mapping)
            pm.feedback_pending = False
            self._save_progress()

        keywords = initial_keywords
        while True:
            self._run_download_loop(keywords)
            if self._stop_requested:
                break
            self._flush_live_instructions_on_exit()
            if self._stop_requested:
                break
            self._process_pending_reviews()
            if self._stop_requested:
                break
            needs_refill = self._check_continue_after_deletion()
            # Iteration budget exhausted: the download loop cannot run a
            # single iteration anymore, so re-entering it after deletions
            # would spin forever without progress — stop here instead
            if self.current_iteration >= CONFIG.max_iterations:
                logger.info("Iteration budget exhausted (%d/%d), stopping",
                            self.current_iteration, CONFIG.max_iterations)
                break
            if not needs_refill:
                break
            logger.info("Restarting download loop after deletion...")
            keywords = self._current_keywords

    def _run_download_loop(self, keywords: List[str]):
        """Single download loop body: runs until target met, paused or capped."""
        self._current_keywords = keywords
        total_downloaded = 0

        while True:
            # Live-channel checkpoint: honour pause/stop, hot-update state
            if self._control_checkpoint():
                logger.info("Stopping: user requested stop via live channel")
                break

            should_continue, reason = self._should_continue_by_category()
            if not should_continue:
                logger.info("Stopping: %s", reason)
                break

            if self.current_iteration >= CONFIG.max_iterations:
                logger.info("Stopping: max iterations reached (%d)",
                            CONFIG.max_iterations)
                break

            self.current_iteration += 1
            logger.info("=" * 60)
            logger.info("Iteration #%d", self.current_iteration)
            logger.info("=" * 60)
            logger.info("Category progress:\n%s",
                        self.progress_manager.get_category_progress())

            # Determine keywords for this iteration
            iteration_keywords = self._select_iteration_keywords(keywords)
            iteration_keywords = self._get_priority_keywords(iteration_keywords)
            logger.info("Keywords this iteration: %d", len(iteration_keywords))

            # Execute download
            iteration_downloaded, downloaded_files = \
                self._execute_download_iteration(iteration_keywords)
            if self._download_should_stop():
                break
            total_downloaded += iteration_downloaded
            logger.info("Iteration downloaded: %d (total: %d/%d)",
                        iteration_downloaded, total_downloaded, self.progress_manager.total_target)

            # Review scope routing: normally per-keyword sampling by
            # SAMPLE_RATIO is enough, no full review at the end of every
            # iteration; a one-shot full review is triggered here only when
            # the page issues a "review all" directive (one-shot, then
            # automatically falls back to sampling)
            if self.review_scope == "all":
                self._execute_quality_evaluation([])
            elif not downloaded_files and total_downloaded > 0 \
                    and self.current_iteration % 3 == 0:
                logger.info("Mid-iteration check: sampling downloaded images...")
                all_images = self.evaluator.get_downloaded_images()
                if all_images:
                    self._execute_quality_evaluation([str(f) for f in all_images])

            # Periodic deletion flush: without this, low-quality images
            # queued mid-loop stay on disk (and keep inflating category
            # counts) until the whole loop exits. The count comes from
            # the evaluation ledger (not the in-memory queue) so a
            # backlog left over from a previous run also triggers a flush
            self._flush_pending_deletions_if_needed()

            if self._download_should_stop():
                break
            # Record this batch even when done, but don't spend model calls
            # generating unused keywords for a completed task.
            more = (
                self.current_iteration < CONFIG.max_iterations
                and self._should_continue_by_category()[0]
            )
            feedback_result = self._execute_feedback_cycle(expand=more)
            if feedback_result:
                self.progress_manager.feedback_pending = False

            # Keyword quality statistics are already written inside the
            # feedback loop (evaluate_and_update) to the knowledge base as
            # the single ledger; no parallel bookkeeping here

            # Update keywords
            next_keywords = feedback_result.get("next_keywords", keywords)
            if next_keywords != keywords:
                self.keyword_manager.update_keyword_category_mapping(
                    next_keywords, keywords
                )
            keywords = next_keywords
            self._current_keywords = keywords
            self.effectiveness_history.append(
                feedback_result.get("update_result", {})
            )

            # Iteration report
            logger.info(feedback_result.get("report", ""))

            # Keyword replenishment: call the LLM only when this iteration
            # downloaded nothing or every 3 iterations, to avoid spending
            # every iteration generating keywords while downloads stall;
            # generated results are fed straight back into the next
            # iteration so they are actually used for downloading
            if more and (iteration_downloaded == 0 or self.current_iteration % 3 == 0):
                self._generate_keywords_for_under_target(keywords)
                if self._current_keywords:
                    keywords = self._current_keywords

            self._is_resumed = False
            self._save_progress()
            if more:
                self.live_channel.wakeup.wait(CONFIG.iteration_pause_seconds)

    def _flush_live_instructions_on_exit(self):
        """Drain leftover live instructions when a download loop exits.

        Consumes any pending instruction (e.g. "全部审核" submitted after
        all targets were met) and, if the review scope was switched to
        "all", runs the one-shot full review so no instruction is ever
        left stuck in the pending state.
        """
        if self._control_checkpoint():
            return
        if self.review_scope == "all":
            logger.info("Loop finished: executing one-shot full review")
            self._execute_quality_evaluation([])

    def _filter_target_met_keywords(self, keywords: List[str]) -> List[str]:
        """Drop keywords whose category reached its target or is paused.

        Without this, an entire iteration can be spent on keywords of a
        finished category (all skipped, 0 downloads) before the feedback
        cycle regenerates keywords for the under-target ones.
        """
        paused = self.progress_manager.paused_categories
        usable: List[str] = []
        for kw in keywords:
            cat = self.keyword_manager.keyword_to_category.get(kw.lower())
            if cat and (cat in paused or not self.progress_manager.remaining_for(cat)):
                continue
            usable.append(kw)
        dropped = len(keywords) - len(usable)
        if dropped:
            logger.info("Dropped %d keyword(s) of target-met/paused categories",
                        dropped)
        return usable

    def _under_target_categories(self) -> List[tuple]:
        """Under-target categories excluding those paused via live console."""
        under_target = self.progress_manager.get_under_target_categories()
        paused = self.progress_manager.paused_categories
        if not paused:
            return under_target
        return [t for t in under_target if t[0] not in paused]

    def _keywords_for_under_target_or(self, fallback: List[str]) -> List[str]:
        """Generate keywords for under-target categories, else keep fallback."""
        under_target = self._under_target_categories()
        if under_target:
            new_kws = self._generate_new_keywords_for_categories(under_target)
            if new_kws:
                return new_kws
        return fallback

    def _select_iteration_keywords(self, keywords: List[str]) -> List[str]:
        """Select keywords for the current iteration."""
        # Resume mode: prefer saved keywords
        if self._is_resumed and self.keyword_manager.used_keywords:
            logger.info("[Resume] Using saved keywords")
            usable = [
                kw for kw in self.keyword_manager.used_keywords
                if self.knowledge_base.get_keyword_effectiveness(kw) != "poor"
            ]
            usable = self._filter_target_met_keywords(usable)
            if usable:
                # Saved keywords often cover only part of the categories
                # (e.g. after the requirement doc was extended): generate
                # keywords for the uncovered under-target categories right
                # away so all categories download in parallel from the
                # first iteration instead of burning a whole iteration on
                # the stale single-category keywords
                covered = {
                    self.keyword_manager.keyword_to_category.get(kw.lower())
                    for kw in usable
                }
                uncovered = [
                    item for item in self._under_target_categories()
                    if item[0] not in covered
                ]
                extra: List[str] = []
                if uncovered:
                    logger.info(
                        "  %d under-target categories have no keywords yet, "
                        "generating...", len(uncovered),
                    )
                    extra = self._generate_new_keywords_for_categories(
                        uncovered
                    )
                logger.info("  Usable keywords: %d (+%d generated)",
                            len(usable), len(extra))
                return usable + extra

            # All saved keywords are poor/target-met; generate new ones
            # for under-target categories
            self._is_resumed = False
            under_target = self._under_target_categories()
            if under_target:
                new_kws = self._generate_new_keywords_for_categories(under_target)
                if new_kws:
                    return new_kws

        # Normal flow: use strategy
        strategy = self.keyword_manager.select_strategy(
            self.current_iteration, self.effectiveness_history
        )
        logger.info("Strategy: %s", strategy)
        iteration_kws = self.keyword_manager.apply_strategy(strategy, keywords)
        new_strategy_kws = [
            kw for kw in iteration_kws
            if kw.lower() not in self.keyword_manager.keyword_to_category
        ]
        if new_strategy_kws:
            self.keyword_manager.update_keyword_category_mapping(
                new_strategy_kws, keywords
            )

        # Avoid wasting a whole iteration on target-met categories
        filtered = self._filter_target_met_keywords(iteration_kws)
        if not filtered:
            filtered = self._keywords_for_under_target_or(iteration_kws)
        return filtered

    def _should_continue_by_category(self) -> Tuple[bool, str]:
        """Check whether iteration should continue based on category targets."""
        return self.progress_manager.should_continue_by_category()

    def _get_priority_keywords(self, keywords: List[str]) -> List[str]:
        """Sort keywords by category priority (largest gap first)."""
        return self.progress_manager.get_priority_keywords(keywords)

    # ------------------------------------------------------------------ #
    #  Live channel (human-in-the-loop hot update)                          #
    # ------------------------------------------------------------------ #

    def _build_directive_context(self) -> Dict:
        """Current-state context passed to the directive parser."""
        paused = self.progress_manager.paused_categories
        review_paused = self.progress_manager.paused_review_categories
        return {
            "categories": {
                cat: list(kws[:8]) for cat, kws in self.categories.items()
            },
            "current_keywords": list(self._current_keywords[:15]),
            "criteria": self.evaluator.requirement_criteria,
            "paused_categories": sorted(paused),
            "paused_review_categories": sorted(review_paused),
        }

    def _control_checkpoint(self, fast_only: bool = False) -> bool:
        """Keep consuming commands while paused. A stop ends both loops."""
        while not self._stop_requested:
            self._apply_live_instructions(fast_only=fast_only)
            if self._stop_requested or self._pause_event.is_set():
                break
            self.live_channel.wakeup.wait(timeout=0.5)
        return self._stop_requested

    def _download_should_stop(self) -> bool:
        """Cheap check used on the controller thread inside download batches."""
        if self.live_channel.wakeup.is_set() or not self._pause_event.is_set():
            return self._control_checkpoint(fast_only=True)
        return self._stop_requested

    def _apply_live_instructions(self, fast_only: bool = False):
        """
        Consume pending live instructions and hot-update crawler state.

        Called at iteration boundaries (full apply) and between keywords
        (fast_only: criteria/stop/pause/resume apply instantly, the rest
        are deferred to the next iteration boundary).
        """
        try:
            actions = list(self._deferred_actions)
            self._deferred_actions = []

            for item in self.live_channel.drain_pending():
                logger.info("[Live] Instruction #%s: %s",
                            item.get("id"), item.get("text"))
                directive = parse_directive(
                    item.get("text", ""), self._build_directive_context()
                )
                logger.info("[Live] Parsed: %s", directive.get("summary"))
                actions.extend(directive.get("actions", []))

            if not actions:
                return

            applied, deferred = self.directive_applier.apply(
                actions, fast_only=fast_only
            )
            self._deferred_actions = deferred
            if deferred:
                logger.info(
                    "[Live] %d action(s) deferred to next iteration boundary",
                    len(deferred),
                )
            if applied:
                self._save_progress()

        except Exception as e:
            logger.error("[Live] Failed to apply instructions: %s", e)
            logger.debug(traceback.format_exc())

    def get_status_snapshot(self) -> Dict:
        """Thread-safe crawler snapshot for the live console."""
        with self._progress_lock:
            return {
                "iteration": self.current_iteration,
                "paused": not self._pause_event.is_set(),
                "stop_requested": self._stop_requested,
                "pending_instructions": self.live_channel.pending_count(),
                "pending_samples": len(self.progress_manager.pending_samples),
                "current_keywords": list(self._current_keywords),
                "category_progress":
                    self.progress_manager.get_category_progress(),
                "criteria": self.evaluator.requirement_criteria,
                "default_criteria": DEFAULT_REQUIREMENT_CRITERIA.format(
                    min_score=CONFIG.min_quality_score
                ),
                "review_scope": self.review_scope,
                "review_category": self.review_category,
                "categories": list(self.categories.keys()),
                "paused_categories":
                    sorted(self.progress_manager.paused_categories),
                "paused_review_categories":
                    sorted(self.progress_manager.paused_review_categories),
                "directive_log": list(self.live_directive_log[-10:]),
                "reference_count": len(self.reference_pool.list_references()),
            }

    def find_downloaded_image(self, filename: str) -> Optional[Path]:
        """Locate a downloaded image by file name (case-insensitive)."""
        target = (filename or "").strip().lower()
        if not target:
            return None
        for image_path in self.evaluator.get_downloaded_images():
            if image_path.name.lower() == target:
                return image_path
        return None

    def _generate_keywords_for_under_target(self, keywords: List[str]):
        """Generate new keywords for categories that haven't met their target."""
        raw_under_target = self.progress_manager.get_under_target_categories()
        under_target = self._under_target_categories()
        if under_target:
            logger.info("Found %d under-target categories, generating keywords...",
                        len(under_target))
            new_kws = self._generate_new_keywords_for_categories(under_target)
            if new_kws:
                self._current_keywords = new_kws
                return

        if raw_under_target:
            # All under-target categories are paused: no point wasting an LLM call to generate new keywords
            logger.info("All under-target categories are paused, "
                        "skip keyword generation")
            return

        logger.info("No new images downloaded, trying new keywords...")
        new_kws = self.feedback_loop.generate_optimized_keywords(
            self._current_keywords, num_keywords=CONFIG.keywords_per_expansion,
        )
        self.keyword_manager.update_keyword_category_mapping(
            new_kws, self._current_keywords
        )
        self._current_keywords = new_kws

    def _generate_new_keywords_for_categories(
        self, under_target: List[tuple],
    ) -> List[str]:
        """Generate keywords for a list of under-target categories."""
        new_keywords: List[str] = []
        for category, gap, existing_kw in under_target:
            logger.info("  %s: gap %d, %d existing keywords",
                        category, gap, len(existing_kw))
            cat_kws = self.keyword_manager.generate_category_keywords(
                category, existing_kw,
                category_download_counts=self.progress_manager.category_download_counts,
                global_downloaded_ids=self.global_downloaded_ids,
                target_count=self.progress_manager._target_of(category),
            )
            for kw in cat_kws:
                self.keyword_manager.keyword_to_category[kw.lower()] = category
            new_keywords.extend(cat_kws)
            logger.info("    Generated %d new keywords", len(cat_kws))

        if new_keywords:
            logger.info("Total new keywords: %d", len(new_keywords))
        else:
            logger.warning("Could not generate new keywords")

        return new_keywords

    # ------------------------------------------------------------------ #
    #  Download execution                                                  #
    # ------------------------------------------------------------------ #

    def _review_pipeline(self) -> ReviewPipeline:
        return ReviewPipeline(
            self.evaluator, self.progress_manager, self._queue_low_quality,
        )

    def _execute_download_iteration(
        self, keywords: List[str],
    ) -> Tuple[int, List[str]]:
        """Finish scoring before the feedback cycle sees this iteration."""
        with self._review_pipeline() as reviews:
            return self._download_keywords(keywords, reviews)

    def _download_keywords(
        self, keywords: List[str], reviews: ReviewPipeline,
    ) -> Tuple[int, List[str]]:
        logger.info("Executing download, keywords: %s...", keywords[:3])
        logger.info("Per-keyword target: %d", CONFIG.images_per_keyword)

        total_downloaded = 0
        all_downloaded_files: List[str] = []

        available_platforms = get_enabled_platforms()
        if not available_platforms:
            raise RuntimeError("No download platforms available")

        logger.info("Using platforms: %s", ", ".join(available_platforms))
        completed_keywords = 0

        for index, keyword in enumerate(keywords):
            if self._control_checkpoint(fast_only=True) or reviews.wait_for_space():
                break
            if reviews.pump():
                break
            reviews.flush()
            self._flush_pending_deletions_if_needed()

            offset = index % len(available_platforms)
            platform = available_platforms[offset]
            category = self.keyword_manager.keyword_to_category.get(
                keyword.lower()
            )
            if not category or category == "uncategorized":
                logger.info("[%s] Skip: %s (no category)", platform, keyword)
                continue

            # Category paused live from the page: takes effect per keyword instantly, no search is issued
            if category in self.progress_manager.paused_categories:
                logger.info("[%s] Skip: %s (%s download paused)",
                            platform, keyword, category)
                continue

            if self.knowledge_base.get_keyword_effectiveness(keyword) == "poor":
                logger.info("[%s] Skip: %s (poor)", platform, keyword)
                continue

            cat_data = self.progress_manager.category_download_counts.get(
                category, {"total": 0, "keywords": {}}
            )
            current_count = cat_data.get("total", 0)
            cat_target = self.progress_manager._target_of(category)
            budget = min(CONFIG.images_per_keyword, self.progress_manager.remaining_for(category))
            if budget <= 0:
                logger.info("[%s] Skip: %s (%s reached target)",
                            platform, keyword, category)
                continue

            platform = self.downloader.select_search_platform(available_platforms, offset)
            dl = self.downloader.get_downloader(platform)
            logger.info("[%s] Searching: %s", platform, keyword)
            logger.info("  Category: %s (%d/%d)", category, current_count, cat_target)
            dl.should_stop = reviews.pump
            try:
                downloaded, files, duplicate_count, total_searched = dl.download_batch(
                    keyword, budget,
                    category=category,
                    global_downloaded_ids=self.global_downloaded_ids,
                )
            except Exception as e:
                logger.error("Download failed: %s", e)
                continue
            finally:
                dl.should_stop = self._download_should_stop

            total_downloaded += downloaded
            all_downloaded_files.extend(files)

            # Update shared state under lock
            with self._id_lock:
                for fpath in files:
                    fid = Path(fpath).stem
                    if fid:
                        self.global_downloaded_ids.add(fid)
                if category not in self.category_downloaded_ids:
                    self.category_downloaded_ids[category] = set()
                cat_new = 0
                for fpath in files:
                    fid = Path(fpath).stem
                    if fid and fid not in self.category_downloaded_ids[category]:
                        self.category_downloaded_ids[category].add(fid)
                        cat_new += 1

            self.keyword_manager.update_keyword_duplicate_rate(
                keyword, downloaded, duplicate_count, total_searched
            )
            self.keyword_manager.add_used_keyword(keyword)
            self.progress_manager.update_category_count(
                category, keyword, cat_new
            )

            if keyword not in self.keyword_mapping:
                self.keyword_mapping[keyword] = []
            self.keyword_mapping[keyword].extend(
                [Path(f).name for f in files]
            )

            if files:
                self.progress_manager.feedback_pending = True
                # A full review can target a different category. Preserve this
                # batch's normal sample and let full review skip valid scores.
                reviews.enqueue(self._sample_for_review(files), keyword, category)
                if self.review_scope == "all" and not self._download_should_stop():
                    reviews.drain()
                    if not self._stop_requested and self.review_scope == "all":
                        self._execute_quality_evaluation([])

            completed_keywords += 1
            if completed_keywords % CONFIG.progress_save_interval_keywords == 0:
                self._save_progress()

        return total_downloaded, all_downloaded_files

    # ------------------------------------------------------------------ #
    #  Quality evaluation                                                  #
    # ------------------------------------------------------------------ #

    def _sample_for_review(self, files: List[str]) -> List[Path]:
        """Skip paused categories and preserve earlier grades and keep decisions."""
        paused = {c.lower() for c in self.progress_manager.paused_review_categories}
        eligible = [
            path for path in map(Path, files)
            if path.is_file() and path.parent.name.lower() not in paused
            and not is_valid_evaluation(self.evaluator.evaluations.get(path.name))
        ]
        return self.evaluator.stratified_sample(eligible, CONFIG.sample_ratio)

    def _execute_quality_evaluation(self, downloaded_files: List[str]):
        """Run quality evaluation on downloaded files.

        The review scope is controlled by directive routing:
          - "sample" (default): sampling review by config.env SAMPLE_RATIO
          - "all": after the page issues "review all", evaluate all
            unevaluated images in one shot, then automatically fall back to
            sampling so later iterations do not repeat a full review;
            when review_category is also set, only that category directory
            is reviewed. Full reviews only run when config.env
            ENABLE_FULL_REVIEW=true; otherwise the request is skipped.
        """
        try:
            if self.review_scope == "all":
                review_paused_lower = {
                    c.lower() for c in self.progress_manager.paused_review_categories
                }
                # One-shot full review: fall back to sampling immediately
                # so later iterations do not repeat a full review
                self.review_scope = "sample"

                # Targeted category review: narrow the scope to the given
                # category directory, then clear it
                target_category = self.review_category
                self.review_category = None

                # Full review gate: with ENABLE_FULL_REVIEW=false a full
                # review on a large library would stall the pipeline, so
                # the request is dropped and sampling stays in effect
                if not CONFIG.enable_full_review:
                    logger.warning(
                        "[Step 3] Full review skipped: ENABLE_FULL_REVIEW="
                        "false (only sampling review is allowed)"
                    )
                    return

                all_images = self.evaluator.get_downloaded_images()

                if target_category:
                    cat_lower = target_category.lower()
                    all_images = [
                        p for p in all_images
                        if p.parent.name.lower() == cat_lower
                    ]
                    logger.info("[Step 3] Category review: %s, %d images",
                                target_category, len(all_images))

                targets = [
                    p for p in all_images
                    if not is_valid_evaluation(self.evaluator.evaluations.get(p.name))
                    and p.parent.name.lower() not in review_paused_lower
                    and p.exists()
                ]
                logger.info("[Step 3] Full review: %d images, %d unevaluated",
                            len(all_images), len(targets))
                if not targets:
                    logger.info("All images already evaluated, skip full review")
                    return
            else:
                logger.info("[Step 3] Evaluating %d images...",
                            len(downloaded_files))
                targets = self._sample_for_review(downloaded_files)
                logger.info("Sampled %d images", len(targets))

            results = self.evaluator.evaluate_sample(
                targets,
                keyword_mapping=self.keyword_mapping,
                keyword_to_category=self.keyword_manager.keyword_to_category,
            )

            valid = sum(is_valid_evaluation(data) for data in results.values())
            queued = self._queue_low_quality(results)
            logger.info("Scored %d, failed %d, queued for review %d",
                        valid, len(results) - valid, queued)

        except Exception as e:
            logger.error("Quality evaluation failed: %s", e)
            logger.debug(traceback.format_exc())

    def _flush_pending_deletions_if_needed(self):
        """Flush queued low-quality deletions once over the threshold.

        Called both at iteration boundaries and between keywords: the
        in-memory queue check is cheap and covers the normal case; the
        persisted ledger count is consulted when the queue alone is
        under threshold (e.g. right after a restart emptied the queue),
        so leftover backlog still triggers a flush.
        """
        threshold = CONFIG.pending_review_flush_threshold
        queue_len = len(self.review_orchestrator.pending_review_images)
        if queue_len < threshold \
                and self.evaluator.get_low_quality_images_count() < threshold:
            return
        logger.info(
            "Pending low-quality count over threshold %d "
            "(queue %d): flushing deletions",
            threshold, queue_len,
        )
        self._process_pending_reviews()
        self._recalibrate_counts_after_deletion()
        self._save_progress()

    def _queue_low_quality(self, records: Dict) -> int:
        """Never treat failed or previously processed evaluations as low scores."""
        queue = self.review_orchestrator.pending_review_images
        queued = {item["filename"] for item in queue}
        before = len(queue)
        for filename, data in records.items():
            if filename not in queued and is_pending_low_quality(data):
                queue.append({"filename": filename, "score": data["evaluation"]["overall_score"]})
        return len(queue) - before

    def _sync_pending_queue_from_evaluations(self):
        """Recover pending work without discarding the history used for feedback."""
        self.review_orchestrator.pending_review_images.clear()
        self._queue_low_quality(self.evaluator.evaluations)

    def _process_pending_reviews(self):
        """Process queued low-quality images (also recovers restart losses)."""
        self._sync_pending_queue_from_evaluations()
        self.review_orchestrator.process_pending_reviews()

    def _recalibrate_counts_after_deletion(self):
        """Rescan disk and recalibrate category counts after deletions.

        The dedup set keeps historical IDs (preventing just-deleted images
        from being re-downloaded), while counts reset to the actual on-disk
        file count (reflecting the real gap).
        """
        self.id_collector.scan_all(force=True)
        disk_category = self.id_collector.get_all_category_ids()
        self.global_downloaded_ids.update(self.id_collector.get_global_ids())
        for category, ids in disk_category.items():
            self.category_downloaded_ids.setdefault(category, set()).update(ids)
        for ids in self.category_downloaded_ids.values():
            self.global_downloaded_ids.update(ids)

        pm = self.progress_manager
        pm.global_downloaded_ids = self.global_downloaded_ids
        pm.category_downloaded_ids = self.category_downloaded_ids
        for category, counts in pm.category_download_counts.items():
            counts["total"] = len(disk_category.get(category, ()))

    def _check_continue_after_deletion(self) -> bool:
        """Check if we should continue after deleting low-quality images."""
        self._recalibrate_counts_after_deletion()

        # Check if we should continue based on updated counts
        should_continue, reason = self._should_continue_by_category()
        logger.info("After deletion check: %s", reason)
        return should_continue

    # ------------------------------------------------------------------ #
    #  Feedback cycle                                                      #
    # ------------------------------------------------------------------ #

    def _execute_feedback_cycle(self, *, expand: bool = True) -> Dict:
        """Run one feedback cycle iteration."""
        logger.info("[Step 4] Running feedback cycle...")

        try:
            result = run_feedback_iteration(
                self.feedback_loop,
                self.keyword_mapping,
                self.current_iteration,
                target=self.progress_manager.total_target,
                total_downloaded=self.progress_manager.active_count,
                expand=expand,
            )

            effectiveness = result.get("update_result", {}).get("effectiveness", {})
            self.keyword_manager.keyword_strategy.record_strategy_result(
                self.keyword_manager.keyword_strategy.select_strategy(
                    self.current_iteration, self.effectiveness_history
                ),
                list(self.keyword_mapping.keys()),
                effectiveness,
            )

            logger.info("Feedback cycle done: %d good, %d poor keywords",
                        len(result.get("update_result", {}).get("good_keywords", [])),
                        len(result.get("update_result", {}).get("poor_keywords", [])))
            return result

        except Exception as e:
            logger.error("Feedback cycle failed: %s", e)
            return {}

    # ------------------------------------------------------------------ #
    #  Final report                                                        #
    # ------------------------------------------------------------------ #

    def _generate_final_report(self):
        """Generate and save the final crawling report."""
        logger.info("=" * 60)
        logger.info("Generating final report")
        logger.info("=" * 60)

        target = self.progress_manager.total_target
        total_downloaded = self.progress_manager.active_count
        total_evaluated = sum(map(is_valid_evaluation, self.evaluator.evaluations.values()))
        failed = len(self.evaluator.evaluations) - total_evaluated

        logger.info("## Download stats")
        logger.info("- Total images: %d", total_downloaded)
        logger.info("- Evaluated: %d, failed: %d", total_evaluated, failed)
        logger.info("- Target: %d", target)
        pct = total_downloaded / target * 100 if target else 0
        logger.info("- Completion: %.1f%%", pct)

        logger.info("## Keyword stats")
        logger.info("- Total keywords: %d", len(self.keyword_mapping))
        logger.info("- Good: %d", len(self.knowledge_base.get_good_keywords()))
        logger.info("- Poor: %d", len(self.knowledge_base.get_poor_keywords()))

        logger.info("## Iteration stats")
        logger.info("- Total iterations: %d", self.current_iteration)

        kb_report = self.knowledge_base.generate_report()
        mb_report = self.memory_base.generate_memory_report()
        logger.info("## Knowledge base\n%s", kb_report)
        logger.info("## Memory base\n%s", mb_report)

        # Persist report
        report_file = Path(CONFIG.output_dir) / "final_report.txt"
        with open(report_file, "w", encoding="utf-8") as f:
            f.write("Smart Image Crawler — Final Report\n")
            f.write("=" * 60 + "\n")
            f.write(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            f.write(f"Download stats:\n")
            f.write(f"- Total images: {total_downloaded}\n")
            f.write(f"- Evaluated: {total_evaluated}\n- Failed evaluations: {failed}\n")
            f.write(f"- Target: {target}\n")
            f.write(f"- Completion: {pct:.1f}%\n\n")
            f.write(kb_report)
            f.write("\n" + mb_report)

        logger.info("Report saved to: %s", report_file)

    # ------------------------------------------------------------------ #
    #  Progress persistence                                                #
    # ------------------------------------------------------------------ #

    def _save_progress(self):
        """Save all crawler state to disk."""
        with self._progress_lock:
            pm = self.progress_manager
            pm.current_iteration = self.current_iteration
            pm.keyword_mapping = self.keyword_mapping
            pm.effectiveness_history = self.effectiveness_history
            pm._current_keywords = self._current_keywords
            pm.categories = self.categories
            pm._is_resumed = self._is_resumed
            # Review criteria are persisted with progress so the effective
            # requirement standard is not lost across restarts
            pm.requirement_criteria = self.evaluator.requirement_criteria

            # Sync keyword manager state
            pm.keyword_to_category = self.keyword_manager.keyword_to_category
            pm.used_keywords = self.keyword_manager.used_keywords
            pm.keyword_duplicate_rates = self.keyword_manager.keyword_duplicate_rates

            # Sync ID sets
            pm.global_downloaded_ids = self.global_downloaded_ids
            pm.category_downloaded_ids = self.category_downloaded_ids

            pm.save_progress()

            # Flush keyword stats accumulated in batch mode (the feedback
            # cycle defers knowledge-base writes to a single flush); keeps
            # the ledger durable on every exit path (normal / interrupt /
            # unexpected error)
            self.knowledge_base.flush_keywords()

    def _load_progress(self) -> bool:
        """Load crawler state from disk."""
        if not self.progress_manager.load_progress():
            return False

        pm = self.progress_manager
        self.current_iteration = pm.current_iteration
        self.keyword_mapping = pm.keyword_mapping
        self.effectiveness_history = pm.effectiveness_history
        self._current_keywords = pm._current_keywords
        self.categories = pm.categories
        self._is_resumed = pm._is_resumed

        # Sync to keyword manager
        km = self.keyword_manager
        km.keyword_to_category = pm.keyword_to_category
        km.used_keywords = pm.used_keywords
        km.keyword_duplicate_rates = pm.keyword_duplicate_rates
        km.categories = self.categories

        # Resolve a folder's actual spelling before counting it. Retain
        # historical IDs for deduplication, even when files were removed.
        self.category_downloaded_ids = pm.category_downloaded_ids
        self._reconcile_categories_with_dirs()
        self._init_category_counts()
        self._recalibrate_counts_after_deletion()
        self._prune_ghost_categories()

        # A fingerprinted task can intentionally have no criteria. Only
        # legacy progress needs the fallback to the last historical entry.
        persisted_criteria = pm.requirement_criteria
        if not persisted_criteria and not pm.requirement_fingerprint:
            persisted_criteria = self.evaluator.get_latest_history_criteria()
        if persisted_criteria:
            self.evaluator.set_requirement_criteria(
                persisted_criteria, source="resume", record_history=False,
            )

        logger.info("Progress loaded, iteration: %d", self.current_iteration)
        logger.info("  Keywords: %d", len(self._current_keywords))
        logger.info("  Used keywords: %d", len(km.used_keywords))
        logger.info("  Global IDs: %d", len(self.global_downloaded_ids))
        for cat, data in pm.category_download_counts.items():
            total = data.get("total", 0)
            kw_count = len(data.get("keywords", {}))
            logger.info("    - %s: %d/%d (%d keywords)",
                        cat, total, pm._target_of(cat), kw_count)

        return True


# ------------------------------------------------------------------ #
#  Module-level helpers                                                #
# ------------------------------------------------------------------ #

def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Smart Image Crawler")
    parser.add_argument("--resume", action="store_true",
                        help="Resume previous task")
    parser.add_argument("--total-images", type=int,
                        help="Target download count")
    parser.add_argument("--output-dir", help="Output directory")
    parser.add_argument("--docs-dir", help="Documents directory")
    parser.add_argument("--batch-size", type=int,
                        help="Maximum new images per keyword")

    args = parser.parse_args()

    for flag, value in (("--total-images", args.total_images), ("--batch-size", args.batch_size)):
        if value is not None and value <= 0:
            parser.error(f"{flag} must be positive")
    config_overrides = {}
    if args.total_images:
        config_overrides["total_images"] = args.total_images
    if args.output_dir:
        config_overrides["output_dir"] = args.output_dir
    if args.docs_dir:
        config_overrides["docs_dir"] = args.docs_dir
    if args.batch_size:
        config_overrides["images_per_keyword"] = args.batch_size

    crawler = SmartImageCrawler(config_overrides)

    success = crawler.resume() if args.resume else crawler.run()
    if not success:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
