"""
Image Quality Evaluation Module
=================================

Supports vision-model-based image quality assessment and human review workflow.
"""

import logging
import random
from uuid import uuid4
from typing import List, Dict, Tuple, Optional, Callable
from pathlib import Path
from datetime import datetime
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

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
    "判定为低质量，按配置隔离、删除或人工复核。"
)


_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_LEGACY_FAILURES = (
    "Vision evaluation failed", "Evaluation failed", "Cannot parse JSON response",
    "Basic evaluation (file size heuristic)", "Default evaluation",
    "Image file does not exist",
)


def is_valid_evaluation(record: Dict) -> bool:
    """True for a real score, including retained scores of removed images."""
    if not isinstance(record, dict) or record.get("error"):
        return False
    result = record.get("evaluation")
    if not isinstance(result, dict) or result.get("error"):
        return False
    if record.get("status", "ok") != "ok":
        return False
    if str(result.get("comments", "")).startswith(_LEGACY_FAILURES):
        return False
    score = result.get("overall_score")
    return type(score) in (int, float) and 0 <= score <= 10


def is_active_image(path: Path, output_dir: Path = None) -> bool:
    """Only use visible, regular images inside the task directory, without symlinks."""
    try:
        if path.suffix.lower() not in _IMAGE_EXTENSIONS or not path.is_file():
            return False
        root = Path(output_dir or CONFIG.output_dir).absolute()
        relative = path.absolute().relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            return False
        if path.resolve() != root.resolve() / relative:
            return False
        return True
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def is_pending_low_quality(
    record: Dict, min_score: float = None, output_dir: Path = None,
) -> bool:
    """Only active, unchanged image files under output may enter review."""
    if not is_valid_evaluation(record) or record.get("disposition"):
        return False
    threshold = CONFIG.min_quality_score if min_score is None else min_score
    if record["evaluation"]["overall_score"] >= threshold:
        return False
    try:
        path = Path(record.get("file_path") or "")
        if not is_active_image(path, output_dir):
            return False
        stat = path.stat()
        return (stat.st_size == record.get("file_size", stat.st_size)
                and stat.st_mtime_ns == record.get("mtime_ns", stat.st_mtime_ns))
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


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

        # Only the controller thread may consume live commands.
        self.should_stop: Callable[[], bool] = lambda: False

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

    def record_results(self, changed: Dict):
        """Only the controller commits results. JSON retains snapshot semantics."""
        if not changed:
            return
        storage = get_storage()
        if storage.backend_name == "sqlite":
            storage.save_evaluation_batch(changed)
            self.evaluations.update(changed)
        else:
            self.evaluations.update(changed)
            self.save_evaluations()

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
        return [
            fp for fp in self.output_dir.rglob("*")
            if fp.suffix.lower() in _IMAGE_EXTENSIONS and fp.is_file()
            and not fp.is_symlink()
            and not any(part.startswith(".") for part in fp.relative_to(self.output_dir).parts)
        ]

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

        if not sample_images:
            return results

        # Probe once for the whole batch instead of per image or per worker.
        evaluator = self.evaluator

        def evaluate(path):
            keyword = image_to_keyword.get(path.name, "")
            category = (keyword_to_category or {}).get(keyword.lower(), "")
            return self._evaluate_single_image(path, keyword, category, evaluator)

        concurrency = max(1, CONFIG.eval_max_concurrent)
        if concurrency == 1:
            for path in sample_images:
                if self.should_stop():
                    break
                results[path.name] = evaluate(path)
        else:
            # A bounded work queue lets stop take effect before the entire
            # library has been submitted. Finish the in-flight requests only.
            images = iter(sample_images)
            pending = {}
            scheduling = True
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                while scheduling or pending:
                    if scheduling and self.should_stop():
                        scheduling = False
                    while scheduling and len(pending) < concurrency:
                        path = next(images, None)
                        if path is None:
                            scheduling = False
                            break
                        pending[pool.submit(evaluate, path)] = path
                    if pending:
                        done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                        for future in done:
                            path = pending.pop(future)
                            results[path.name] = future.result()

        self.record_results(results)
        return results

    def _evaluate_single_image(
        self, image_path: Path,
        search_keyword: str = "", category: str = "",
        evaluator: Optional[LLMImageEvaluator] = None,
    ) -> Dict:
        """Evaluate a single image (thread-safe)."""
        record = {
            "file_path": str(image_path),
            "search_keyword": search_keyword,
            "category": category,
            "evaluated_at": datetime.now().isoformat(),
        }
        try:
            evaluator = evaluator or self._evaluator
            if evaluator is None:
                raise RuntimeError("No vision model available")
            stat = image_path.stat()
            references = []
            if self.reference_pool is not None:
                references = [
                    p for p in self.reference_pool.get_reference_paths()
                    if p.stem != image_path.stem
                ]
            result = evaluator.evaluate_image(
                str(image_path),
                search_keyword=search_keyword,
                category=category,
                criteria=self.requirement_criteria or None,
                reference_images=references or None,
            )
            if not is_valid_evaluation({"evaluation": result}):
                raise ValueError("Invalid or missing vision score")
            record.update(status="ok", evaluation=result, file_size=stat.st_size,
                          mtime_ns=stat.st_mtime_ns)
        except Exception as exc:
            logger.warning("Evaluation failed for %s: %s", image_path.name, exc)
            record.update(status="failed", evaluation={}, error=str(exc) or type(exc).__name__)
        return record

    # ------------------------------------------------------------------ #
    #  Low-quality image management                                        #
    # ------------------------------------------------------------------ #

    def get_low_quality_images_count(self, min_score: float = None) -> int:
        """Count only actionable low scores, including those from earlier runs."""
        return sum(
            is_pending_low_quality(data, min_score, self.output_dir)
            for data in self.evaluations.values()
        )

    def get_low_quality_images(
        self, min_score: float = None, max_count: int = 20,
    ) -> List[Dict]:
        """Return active low-quality images sorted by score (ascending)."""
        low_quality = []
        for filename, data in self.evaluations.items():
            if not is_pending_low_quality(data, min_score, self.output_dir):
                continue
            evaluation = data["evaluation"]
            low_quality.append({
                "filename": filename,
                "score": evaluation["overall_score"],
                "relevance_score": evaluation.get("relevance_score", 0),
                "image_content": evaluation.get("image_content", ""),
                "comments": evaluation.get("comments", ""),
                "file_path": data["file_path"],
                "search_keyword": data.get("search_keyword", ""),
            })
        low_quality.sort(key=lambda x: x["score"])
        return low_quality[:max_count]

    def auto_delete_low_quality_images(self, auto_delete_threshold: float = None):
        """Permanently delete only when the user explicitly enabled this policy."""
        if not CONFIG.auto_delete:
            return 0, []
        return self._process_low_quality(delete=True, threshold=auto_delete_threshold)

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
        """Apply the configured policy and return (removed from library, errors)."""
        if CONFIG.auto_delete:
            return self.auto_delete_low_quality_images()
        if CONFIG.enable_quarantine:
            return self._process_low_quality(delete=False)
        if not CONFIG.enable_web_ui:
            return 0, []

        low_quality = self.get_low_quality_images(max_count=max_review_count)
        if not low_quality:
            return 0, []
        from web_reviewer import review_images_web
        return review_images_web(
            self, low_quality, port=web_port or CONFIG.live_console_port + 1,
        )

    def _quarantine(self, path: Path) -> Path:
        """Keep the category structure and never replace an earlier copy."""
        root = self.output_dir.absolute()
        target = root / ".quarantine" / path.absolute().relative_to(root)
        if target.parent.resolve() != root.resolve() / target.parent.relative_to(root):
            raise ValueError("Refusing symlink in quarantine directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            target = target.with_name(f"{target.stem}-{uuid4().hex}{target.suffix}")
        path.rename(target)
        return target

    def _process_low_quality(
        self, delete: bool, threshold: float = None, decisions: Dict[str, bool] = None,
    ) -> Tuple[int, List[str]]:
        """Retain scores independently of quarantine, deletion and human decisions."""
        removed = 0
        changed = {}
        errors = []
        for filename, data in self.evaluations.items():
            if decisions is not None and filename not in decisions:
                continue
            if not is_pending_low_quality(data, threshold, self.output_dir):
                continue
            path = Path(data["file_path"])
            if filename != path.name:
                errors.append(f"Evaluation filename mismatch: {filename}")
                continue
            try:
                if decisions is not None and not decisions[filename]:
                    data["disposition"] = "kept"
                    changed[filename] = data
                    continue
                if delete:
                    path.unlink()
                    data["disposition"] = "deleted"
                else:
                    data["quarantine_path"] = str(self._quarantine(path))
                    data["disposition"] = "quarantined"
                changed[filename] = data
                removed += 1
            except (OSError, ValueError) as exc:
                errors.append(f"Could not process {filename}: {exc}")

        self.record_results(changed)
        return removed, errors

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
        """Apply the same safety checks to legacy deferred deletion requests."""
        if not CONFIG.auto_delete:
            return 0, []
        decisions = {
            Path(item["path"]).name: True for item in self.deleted_images
            if self.evaluations.get(Path(item["path"]).name, {}).get("file_path") == item["path"]
        }
        removed, errors = self._process_low_quality(delete=True, decisions=decisions)
        self.deleted_images = [item for item in self.deleted_images if Path(item["path"]).exists()]
        self.save_deleted_images()
        return removed, errors
