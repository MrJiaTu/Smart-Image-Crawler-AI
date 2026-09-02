"""
Image Quality Evaluation Module
=================================

Supports vision-model-based image quality assessment and human review workflow.
"""

import os
import random
import logging
from typing import List, Dict, Tuple, Optional, Any
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

from config import CONFIG
from storage import get_storage
from llm_client import LLMClientFactory, ImageEvaluator as LLMImageEvaluator

logger = logging.getLogger(__name__)

# Default scoring rules actually applied when no custom requirement criteria
# are set (shown on the page; consistent with the four scoring dimensions of
# the evaluation prompt)
DEFAULT_REQUIREMENT_CRITERIA = (
    "未设置自定义需求审核标准，当前按默认四维评分（各 0-10 分）："
    "1) 技术质量：清晰度、分辨率、曝光、构图；"
    "2) 内容相关性：是否匹配搜索关键词与所属分类；"
    "3) 美观度：视觉吸引力、色彩和谐、艺术性；"
    "4) 实用性：是否可用于商业、设计或展示用途。"
    "综合分低于 MIN_QUALITY_SCORE（config.env，当前 {min_score}）的图片"
    "判定为低质量，进入人工复核队列。"
)


class ImageQualityEvaluator:
    """Image quality evaluator with stratified sampling and parallel processing."""

    def __init__(self, output_dir: str = None):
        self.output_dir = Path(output_dir or CONFIG.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.evaluation_dir = self.output_dir / ".evaluations"
        self.evaluation_dir.mkdir(exist_ok=True)

        # Load existing data from the storage backend
        storage = get_storage()
        self.evaluations: Dict = storage.load_evaluations()
        self.deleted_images: List = storage.load_document("deleted_images", [])
        self.pending_review: List = storage.load_document("pending_review", [])

        # Lazy-initialised LLM evaluator
        self._evaluator: Optional[LLMImageEvaluator] = None

        # Requirement-understanding review criteria: used as the basis for
        # judging whether an image meets the requirement during evaluation
        self.requirement_criteria: str = ""

        # Human reference pool (injected by the controller): used as positive
        # sample anchors during evaluation
        self.reference_pool = None

        # Concurrency control
        self._eval_lock = Lock()

    @property
    def evaluator(self) -> Optional[LLMImageEvaluator]:
        """Lazy-initialise the LLM-based evaluator."""
        if self._evaluator is None:
            try:
                # Route by DEFAULT_EVALUATION_MODEL (lmstudio/doubao);
                # auto-fall back to the other vision model when the
                # preferred one is unavailable
                client = LLMClientFactory.get_evaluation_client()
                self._evaluator = LLMImageEvaluator(client)
            except Exception as e:
                logger.warning("Cannot initialise image evaluator: %s", e)
                self._evaluator = None
        return self._evaluator

    def set_requirement_criteria(
        self, criteria: str, source: str = "system",
        record_history: bool = True,
    ):
        """Set the requirement-understanding text used as review standard.

        Every change is appended to a version history so criteria
        evolution stays auditable. Pass record_history=False when
        restoring a persisted criteria on resume (it is already recorded).
        """
        criteria = (criteria or "").strip()
        if not criteria or criteria == self.requirement_criteria:
            return
        self.requirement_criteria = criteria
        if record_history:
            self._record_criteria_version(criteria, source)
        else:
            logger.info("Criteria restored (source: %s)", source)

    def get_latest_history_criteria(self) -> str:
        """Return the most recent criteria from the version history file.

        Used to recover the effective criteria from old progress files
        that predate criteria persistence.
        """
        history = get_storage().load_document("criteria_history", [])
        if isinstance(history, list) and history:
            last = history[-1]
            if isinstance(last, dict):
                return str(last.get("criteria", "")).strip()
        return ""

    def _record_criteria_version(self, criteria: str, source: str):
        """Append a criteria version entry to the history file."""
        try:
            history = get_storage().load_document("criteria_history", [])
            next_version = len(history) + 1
            history.append({
                "version": next_version,
                "criteria": criteria,
                "source": source,
                "updated_at": datetime.now().isoformat(),
            })
            # Keep only the latest 50 versions to prevent unbounded file growth
            get_storage().save_document("criteria_history", history[-50:])
            logger.info("Criteria updated to v%d (source: %s)",
                        next_version, source)
        except Exception as e:
            logger.warning("Failed to record criteria version: %s", e)

    # ------------------------------------------------------------------ #
    #  Persistence helpers                                                 #
    # ------------------------------------------------------------------ #

    def save_evaluations(self):
        """Persist the in-memory evaluation map via the storage backend."""
        get_storage().save_evaluations(self.evaluations)

    def save_deleted_images(self):
        """Persist the deleted-image list via the storage backend."""
        get_storage().save_document("deleted_images", self.deleted_images)

    def save_pending_review(self):
        """Persist the pending-review queue via the storage backend."""
        get_storage().save_document("pending_review", self.pending_review)

    # ------------------------------------------------------------------ #
    #  Image discovery                                                     #
    # ------------------------------------------------------------------ #

    def get_downloaded_images(self) -> List[Path]:
        """Recursively discover all downloaded image files."""
        image_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
        images: List[Path] = []

        for fp in self.output_dir.rglob("*"):
            if (fp.is_file()
                    and fp.suffix.lower() in image_exts
                    and not fp.name.endswith(".tmp")
                    and ".evaluations" not in str(fp)
                    and ".references" not in str(fp)):
                images.append(fp)

        return images

    # ------------------------------------------------------------------ #
    #  Stratified sampling                                                 #
    # ------------------------------------------------------------------ #

    def stratified_sample(
        self, images: List[Path], sample_ratio: float = None,
    ) -> List[Path]:
        """
        Stratified random sampling by file size.

        Args:
            images: List of image paths.
            sample_ratio: Fraction to sample (default from CONFIG).

        Returns:
            Sampled image paths.
        """
        if sample_ratio is None:
            sample_ratio = CONFIG.sample_ratio

        if not images:
            return []

        sample_size = max(1, int(len(images) * sample_ratio))
        if len(images) <= sample_size:
            return images

        # Sort by file size for stratification
        images_with_size = [(img, img.stat().st_size) for img in images]
        images_with_size.sort(key=lambda x: x[1])

        layer_size = len(images_with_size) // 3
        layers = [
            images_with_size[:layer_size],
            images_with_size[layer_size: 2 * layer_size],
            images_with_size[2 * layer_size:],
        ]

        sampled: List[Path] = []
        samples_per_layer = sample_size // 3

        for layer in layers:
            if not layer:
                continue
            n = min(samples_per_layer, len(layer))
            layer_images = [img for img, _ in layer]
            sampled.extend(random.sample(layer_images, n))

        # Fill remaining slots
        remaining = [img for img in images if img not in sampled]
        if len(sampled) < sample_size and remaining:
            extra = random.sample(
                remaining, min(sample_size - len(sampled), len(remaining))
            )
            sampled.extend(extra)

        return sampled

    # ------------------------------------------------------------------ #
    #  Evaluation                                                          #
    # ------------------------------------------------------------------ #

    def evaluate_sample(
        self,
        sample_images: List[Path],
        keyword_mapping: Dict[str, List[str]] = None,
        keyword_to_category: Dict[str, str] = None,
    ) -> Dict:
        """
        Evaluate sampled images (supports parallel processing).

        Returns:
            Dict mapping filename to evaluation result.
        """
        results: Dict = {}

        # Build reverse mapping: image name -> search keyword
        image_to_keyword: Dict[str, str] = {}
        if keyword_mapping:
            for kw, imgs in keyword_mapping.items():
                for img_name in imgs:
                    image_to_keyword[img_name] = kw

        max_concurrent = getattr(CONFIG, "eval_max_concurrent", 1)
        logger.info("Evaluation config: concurrent=%d, images=%d",
                    max_concurrent, len(sample_images))

        if max_concurrent <= 1:
            return self._evaluate_sequential(
                sample_images, image_to_keyword, keyword_to_category
            )
        else:
            return self._evaluate_parallel(
                sample_images, image_to_keyword, keyword_to_category,
                max_concurrent,
            )

    def _evaluate_sequential(
        self, sample_images: List[Path],
        image_to_keyword: Dict, keyword_to_category: Dict,
    ) -> Dict:
        """Sequential evaluation."""
        results: Dict = {}
        for i, image_path in enumerate(sample_images, 1):
            logger.info("  Evaluating %d/%d: %s",
                        i, len(sample_images), image_path.name)

            search_kw = image_to_keyword.get(image_path.name, "")
            category = ""
            if keyword_to_category and search_kw:
                category = keyword_to_category.get(search_kw.lower(), "")

            result = self._evaluate_single_image(image_path, search_kw, category)
            results[image_path.name] = result
            self.evaluations[image_path.name] = result

        self.save_evaluations()
        return results

    def _evaluate_parallel(
        self, sample_images: List[Path],
        image_to_keyword: Dict, keyword_to_category: Dict,
        max_concurrent: int,
    ) -> Dict:
        """Parallel evaluation using thread pool."""
        results: Dict = {}
        total = len(sample_images)
        completed = 0

        logger.info("Starting parallel evaluation (concurrency: %d)", max_concurrent)

        with ThreadPoolExecutor(max_workers=max_concurrent) as executor:
            futures = {}
            for image_path in sample_images:
                search_kw = image_to_keyword.get(image_path.name, "")
                category = ""
                if keyword_to_category and search_kw:
                    category = keyword_to_category.get(search_kw.lower(), "")

                future = executor.submit(
                    self._evaluate_single_image,
                    image_path, search_kw, category,
                )
                futures[future] = image_path

            for future in as_completed(futures):
                image_path = futures[future]
                completed += 1

                try:
                    result = future.result()
                    results[image_path.name] = result
                    with self._eval_lock:
                        self.evaluations[image_path.name] = result
                    score = result.get("evaluation", {}).get("overall_score", 0)
                    logger.info("  [%d/%d] %s - score: %.1f",
                                completed, total, image_path.name, score)
                except Exception as e:
                    logger.error("  [%d/%d] %s - error: %s",
                                 completed, total, image_path.name, e)
                    results[image_path.name] = {
                        "evaluation": {
                            "overall_score": 0,
                            "comments": f"Evaluation failed: {e}",
                        },
                        "evaluated_at": datetime.now().isoformat(),
                        "error": str(e),
                    }

        with self._eval_lock:
            self.save_evaluations()

        return results

    def _evaluate_single_image(
        self, image_path: Path,
        search_keyword: str = "", category: str = "",
    ) -> Dict:
        """Evaluate a single image (thread-safe)."""
        try:
            if self.evaluator:
                # Human-approved references serve as positive-sample anchors;
                # never use the image under evaluation as its own anchor
                reference_images = None
                if self.reference_pool is not None:
                    reference_images = [
                        p for p in self.reference_pool.get_reference_paths()
                        if p.stem != image_path.stem
                    ] or None

                evaluation = self.evaluator.evaluate_image(
                    str(image_path),
                    search_keyword=search_keyword,
                    category=category,
                    criteria=self.requirement_criteria or None,
                    reference_images=reference_images,
                )
            else:
                evaluation = self._basic_evaluation(image_path)

            return {
                "evaluation": evaluation,
                "evaluated_at": datetime.now().isoformat(),
                "file_size": image_path.stat().st_size,
                "file_path": str(image_path),
                "search_keyword": search_keyword,
                "category": category,
            }
        except Exception as e:
            return {
                "evaluation": {
                    "overall_score": 0,
                    "comments": f"Evaluation failed: {e}",
                },
                "evaluated_at": datetime.now().isoformat(),
                "error": str(e),
            }

    def _basic_evaluation(self, image_path: Path) -> Dict:
        """Heuristic evaluation based on file size only."""
        file_size = image_path.stat().st_size
        if file_size > 5 * 1024 * 1024:
            tech = 8.0
        elif file_size > 1 * 1024 * 1024:
            tech = 6.0
        elif file_size > 100 * 1024:
            tech = 4.0
        else:
            tech = 2.0

        return {
            "technical_score": tech,
            "relevance_score": 5.0,
            "aesthetic_score": 5.0,
            "utility_score": 5.0,
            "overall_score": tech * 0.4 + 5.0 * 0.6,
            "comments": "Basic evaluation (file size heuristic)",
        }

    # ------------------------------------------------------------------ #
    #  Low-quality image management                                        #
    # ------------------------------------------------------------------ #

    def get_low_quality_images_count(self, min_score: float = None) -> int:
        """Count evaluated low-quality images whose file still exists.

        Backed by the persisted evaluation ledger, so the count survives
        restarts (unlike the in-memory pending review queue). Entries
        whose file is already gone are excluded so externally deleted
        images cannot trigger pointless flush cycles.
        """
        if min_score is None:
            min_score = CONFIG.min_quality_score
        count = 0
        for data in self.evaluations.values():
            score = data.get("evaluation", {}).get("overall_score", 0)
            if score >= min_score:
                continue
            file_path = data.get("file_path", "")
            if file_path and os.path.exists(file_path):
                count += 1
        return count

    def get_low_quality_images(
        self, min_score: float = None, max_count: int = 20,
    ) -> List[Dict]:
        """Return low-quality images sorted by score (ascending)."""
        if min_score is None:
            min_score = CONFIG.min_quality_score

        low_quality: List[Dict] = []
        for filename, data in self.evaluations.items():
            evaluation = data.get("evaluation", {})
            score = evaluation.get("overall_score", 0)
            if score < min_score:
                low_quality.append({
                    "filename": filename,
                    "score": score,
                    "relevance_score": evaluation.get("relevance_score", 0),
                    "image_content": evaluation.get("image_content", ""),
                    "comments": evaluation.get("comments", ""),
                    "file_path": data.get("file_path", ""),
                    "search_keyword": data.get("search_keyword", ""),
                })

        low_quality.sort(key=lambda x: x["score"])
        return low_quality[:max_count]

    def auto_delete_low_quality_images(self, auto_delete_threshold: float = None):
        """
        Automatically delete images that are below the quality threshold.
        
        Args:
            auto_delete_threshold: Threshold below which images are automatically deleted.
                                   If None, uses CONFIG.min_quality_score.
                                   
        Returns:
            (deleted_count, error_list)
        """
        if auto_delete_threshold is None:
            auto_delete_threshold = CONFIG.min_quality_score
        
        to_delete: List[Dict] = []
        for filename, data in self.evaluations.items():
            evaluation = data.get("evaluation", {})
            score = evaluation.get("overall_score", 0)
            # Automatically delete images with scores below the threshold
            if score < auto_delete_threshold:
                to_delete.append({
                    "filename": filename,
                    "score": score,
                    "relevance_score": evaluation.get("relevance_score", 0),
                    "image_content": evaluation.get("image_content", ""),
                    "comments": evaluation.get("comments", ""),
                    "file_path": data.get("file_path", ""),
                    "search_keyword": data.get("search_keyword", ""),
                })
        
        if not to_delete:
            logger.info("No images below threshold to auto-delete.")
            return 0, []
        
        logger.info("Auto-deleting %d images below threshold %.1f", 
                    len(to_delete), auto_delete_threshold)
        return self._execute_batch_delete(to_delete)

    def add_to_pending_review(self, image_path: str, reason: str = ""):
        """Add image to pending review queue."""
        if image_path not in [item["path"] for item in self.pending_review]:
            self.pending_review.append({
                "path": image_path,
                "reason": reason,
                "added_at": datetime.now().isoformat(),
            })
            self.save_pending_review()

    def batch_review_low_quality(
        self, max_review_count: int = 20, web_port: int = None,
    ):
        """
        Batch review low-quality images via the web UI (non-blocking).

        No blocking CLI fallback: the project runs as a resident service with
        the live console, and a blocking input() would freeze the download
        loop. When the web UI is unavailable, images stay on disk for later
        manual handling.

        Returns:
            (deleted_count, error_list)
        """
        if web_port is None:
            # Avoid colliding with the resident live console port
            web_port = CONFIG.live_console_port + 1
        # First, auto-delete images that are well below the threshold
        auto_deleted, auto_errors = self.auto_delete_low_quality_images()

        # Then, get remaining low-quality images for review
        low_quality = self.get_low_quality_images(max_count=max_review_count)
        if not low_quality:
            logger.info("No low-quality images to review after auto-deletion.")
            return auto_deleted, auto_errors

        if not CONFIG.enable_web_ui:
            logger.info("Web UI disabled (ENABLE_WEB_UI=false), skipping "
                        "web review (images kept on disk for manual review)")
            return auto_deleted, auto_errors

        try:
            from web_reviewer import review_images_web
            web_deleted, web_errors = review_images_web(
                self, low_quality, port=web_port,
            )
            return auto_deleted + web_deleted, auto_errors + web_errors
        except ImportError:
            logger.warning("Flask not installed, skipping web review "
                           "(images kept on disk for manual review)")
        except Exception as e:
            logger.warning("Web review failed: %s, skipping review "
                           "(images kept on disk for manual review)", e)

        return auto_deleted, auto_errors

    def _execute_batch_delete(
        self, to_delete: List[Dict],
    ) -> Tuple[int, List[str]]:
        """Execute batch file deletion."""
        if not to_delete:
            logger.info("No images to delete.")
            return 0, []

        logger.info("Deleting %d images...", len(to_delete))

        deleted = 0
        errors: List[str] = []

        for img in to_delete:
            file_path = img["file_path"]
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
                    deleted += 1
                    if img["filename"] in self.evaluations:
                        del self.evaluations[img["filename"]]
                        get_storage().delete_evaluation(img["filename"])
                    logger.info("  Deleted: %s", img["filename"])
                else:
                    errors.append(f"File not found: {file_path}")
            except Exception as e:
                errors.append(f"Delete failed {file_path}: {e}")

        self.save_evaluations()
        logger.info("Deletion complete: %d success, %d failed",
                    deleted, len(errors))
        return deleted, errors

    def mark_for_deletion(self, image_path: str, reason: str = ""):
        """Mark an image for deferred deletion."""
        if image_path not in [item["path"] for item in self.deleted_images]:
            self.deleted_images.append({
                "path": image_path,
                "reason": reason,
                "marked_at": datetime.now().isoformat(),
            })
            self.save_deleted_images()

    def delete_marked_images(self) -> Tuple[int, List[str]]:
        """Delete all previously marked images."""
        deleted = 0
        errors: List[str] = []

        for item in self.deleted_images[:]:
            image_path = item["path"]
            try:
                if os.path.exists(image_path):
                    os.remove(image_path)
                    deleted += 1
                    self.deleted_images.remove(item)
                    filename = os.path.basename(image_path)
                    if filename in self.evaluations:
                        del self.evaluations[filename]
                        get_storage().delete_evaluation(filename)
                else:
                    self.deleted_images.remove(item)
            except Exception as e:
                errors.append(f"Delete failed {image_path}: {e}")

        self.save_deleted_images()
        self.save_evaluations()
        return deleted, errors

