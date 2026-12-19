"""
Feedback Loop Mechanism
========================

Optimises keyword expansion based on historical data.
Implements intelligent keyword generation and refinement to improve
image search quality over iterations.
"""

import logging
from typing import List, Dict, Optional
from datetime import datetime

from config import CONFIG
from knowledge_base import KnowledgeBase, MemoryBase
from llm_client import LLMClientFactory, KeywordExpander
from image_evaluator import ImageQualityEvaluator, is_valid_evaluation

logger = logging.getLogger(__name__)


def heuristic_expand_keywords(
    base_keywords: List[str], num_keywords: int,
    modifiers: List[str] = None, scene_words: List[str] = None,
) -> List[str]:
    """Heuristic keyword expansion without LLM.

    Shared fallback for both the feedback loop and the keyword manager:
    original keywords first, then modifier variants, then scene variants.
    """
    modifiers = modifiers or ["modern", "professional", "high quality"]
    expanded = list(base_keywords)
    for kw in base_keywords[:3]:
        for mod in modifiers:
            expanded.append(f"{mod} {kw}")
    if scene_words:
        for scene in scene_words:
            for kw in base_keywords[:2]:
                expanded.append(f"{scene} {kw}")
    return expanded[:num_keywords]


class FeedbackLoop:
    """Manages the feedback loop for keyword optimisation."""

    def __init__(
        self,
        knowledge_base: KnowledgeBase,
        memory_base: MemoryBase,
        evaluator: ImageQualityEvaluator,
    ):
        self.kb = knowledge_base
        self.mb = memory_base
        self.evaluator = evaluator
        self._expander: Optional[KeywordExpander] = None

    @property
    def expander(self) -> Optional[KeywordExpander]:
        """Lazy-initialise keyword expander (API models only)."""
        if self._expander is None:
            try:
                client = LLMClientFactory.get_keyword_client()
                self._expander = KeywordExpander(client)
            except Exception as e:
                logger.warning("Cannot initialise keyword expander: %s", e)
                self._expander = None
        return self._expander

    # ------------------------------------------------------------------ #
    #  Keyword effectiveness analysis                                     #
    # ------------------------------------------------------------------ #

    def analyze_keyword_effectiveness(
        self, keyword_mapping: Dict[str, List[str]],
    ) -> Dict[str, Dict]:
        """
        Analyze how well each keyword performed.

        Returns:
            Dict mapping keyword to effectiveness stats.
        """
        effectiveness: Dict[str, Dict] = {}

        for keyword, image_files in keyword_mapping.items():
            total = len(image_files)
            evaluated = 0
            total_score = 0.0
            low_count = 0

            for filename in image_files:
                record = self.evaluator.evaluations.get(filename)
                if is_valid_evaluation(record):
                    score = record["evaluation"]["overall_score"]
                    evaluated += 1
                    total_score += score
                    if score < CONFIG.min_quality_score:
                        low_count += 1

            avg_score = total_score / evaluated if evaluated else 0

            self.kb.update_keyword_stats(keyword, {
                "total_images": total,
                "evaluated_images": evaluated,
                "average_score": round(avg_score, 2),
                "low_quality_count": low_count,
            })

            effectiveness[keyword] = {
                "total_images": total,
                "evaluated_images": evaluated,
                "average_score": round(avg_score, 2),
                "low_quality_count": low_count,
                "effectiveness": (
                    "unknown" if not evaluated else
                    "good" if avg_score >= CONFIG.min_quality_score else "poor"
                ),
            }

        return effectiveness

    # ------------------------------------------------------------------ #
    #  Optimised keyword generation                                        #
    # ------------------------------------------------------------------ #

    def generate_optimized_keywords(
        self,
        original_keywords: List[str],
        context: str = "",
        num_keywords: int = 5,
    ) -> List[str]:
        """
        Generate optimised keywords using LLM + historical data.

        Falls back to simple expansion if LLM is unavailable.
        """
        good_keywords = self.kb.get_good_keywords()
        poor_keywords = self.kb.get_poor_keywords()
        keyword_insights = self.mb.get_keyword_insights()

        optimization_context = self._build_optimization_context(
            original_keywords, good_keywords, poor_keywords,
            keyword_insights, context,
        )

        if self.expander:
            try:
                # Router picks all available API text models; each expands independently, results are merged
                expanded = self.expander.expand_keywords(
                    original_keywords, optimization_context, num_keywords,
                    parallel=True,
                )
                # Filter out known-poor keywords
                poor_lower = {pk.lower() for pk in poor_keywords}
                filtered = [
                    kw for kw in expanded if kw.lower() not in poor_lower
                ]
                self.mb.add_system_insight(
                    f"Keyword optimisation: {len(original_keywords)} -> "
                    f"{len(filtered)} keywords",
                    optimization_context[:200],
                )
                return filtered[:num_keywords]

            except Exception as e:
                logger.error("Primary model keyword optimisation failed: %s", e)
                # Try DeepSeek as fallback
                try:
                    backup_client = LLMClientFactory.get_client("deepseek")
                    if backup_client.is_available():
                        logger.info("Trying DeepSeek fallback model...")
                        backup_expander = KeywordExpander(backup_client)
                        expanded = backup_expander.expand_keywords(
                            original_keywords, optimization_context, num_keywords,
                        )
                        poor_lower = {pk.lower() for pk in poor_keywords}
                        return [
                            kw for kw in expanded if kw.lower() not in poor_lower
                        ][:num_keywords]
                except Exception as e2:
                    logger.error("Fallback model also failed: %s", e2)

                logger.info("Falling back to simple keyword expansion...")
                return self._simple_keyword_expansion(
                    original_keywords, num_keywords
                )
        else:
            return self._simple_keyword_expansion(
                original_keywords, num_keywords
            )

    def _build_optimization_context(
        self,
        original_keywords: List[str],
        good_keywords: List[str],
        poor_keywords: List[str],
        keyword_insights: Dict,
        context: str,
    ) -> str:
        """Build context string for LLM keyword optimisation."""
        parts: List[str] = []
        if context:
            parts.append(f"Original requirement: {context}")
        if good_keywords:
            parts.append(f"Effective keywords: {', '.join(good_keywords[:10])}")
        if poor_keywords:
            parts.append(
                f"Ineffective keywords (avoid): {', '.join(poor_keywords[:10])}"
            )
        if keyword_insights.get("frequent_patterns"):
            patterns = [
                p["content"]["pattern"]
                for p in keyword_insights["frequent_patterns"][:3]
            ]
            parts.append(f"Effective patterns: {', '.join(patterns)}")
        return "\n".join(parts)

    @staticmethod
    def _simple_keyword_expansion(
        keywords: List[str], num_keywords: int,
    ) -> List[str]:
        """Simple heuristic keyword expansion (no LLM)."""
        return heuristic_expand_keywords(
            keywords, num_keywords,
            modifiers=[
                "modern", "professional", "high quality",
                "creative", "minimalist",
            ],
        )

    # ------------------------------------------------------------------ #
    #  Evaluate & update                                                   #
    # ------------------------------------------------------------------ #

    def evaluate_and_update(
        self, keyword_mapping: Dict[str, List[str]],
    ) -> Dict:
        """Run evaluation, update knowledge base, and return structured result."""
        # Batch mode: analyze_keyword_effectiveness writes per-keyword stats
        # into the knowledge base in memory only; the whole cycle flushes
        # once on context exit instead of one full-document save per keyword
        with self.kb.batch():
            effectiveness = self.analyze_keyword_effectiveness(keyword_mapping)

            report = self._generate_feedback_report(effectiveness)
            self.kb.add_feedback({
                "type": "evaluation_update",
                "effectiveness": effectiveness,
                "report": report,
            })
            self._update_memories(effectiveness)

        return {
            "effectiveness": effectiveness,
            "report": report,
            "good_keywords": [
                kw for kw, s in effectiveness.items()
                if s["effectiveness"] == "good"
            ],
            "poor_keywords": [
                kw for kw, s in effectiveness.items()
                if s["effectiveness"] == "poor"
            ],
        }

    @staticmethod
    def _generate_feedback_report(effectiveness: Dict[str, Dict]) -> str:
        """Generate a text feedback report."""
        total = len(effectiveness)
        good = [kw for kw, s in effectiveness.items() if s["effectiveness"] == "good"]
        poor = [kw for kw, s in effectiveness.items() if s["effectiveness"] == "poor"]

        report = (
            f"Keyword Effectiveness Report\n"
            f"===========================\n\n"
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"## Statistics\n"
            f"- Total keywords: {total}\n"
            f"- Good: {len(good)}\n"
            f"- Poor: {len(poor)}\n"
            f"- Unevaluated: {total - len(good) - len(poor)}\n\n"
            f"## Good keywords\n"
        )
        for kw in good[:10]:
            s = effectiveness[kw]
            report += (
                f"- {kw}: avg {s['average_score']:.1f}, "
                f"{s['low_quality_count']} low-quality\n"
            )
        report += "\n## Poor keywords\n"
        for kw in poor[:10]:
            s = effectiveness[kw]
            report += (
                f"- {kw}: avg {s['average_score']:.1f}, "
                f"{s['low_quality_count']} low-quality\n"
            )
        return report

    def _update_memories(self, effectiveness: Dict[str, Dict]):
        """Record keyword pattern memories."""
        good = [kw for kw, s in effectiveness.items() if s["effectiveness"] == "good"]
        poor = [kw for kw, s in effectiveness.items() if s["effectiveness"] == "poor"]

        if good:
            self.mb.add_keyword_pattern(
                "High-quality image keywords", good, "good",
            )
        if poor:
            self.mb.add_keyword_pattern(
                "Low-quality image keywords", poor, "poor",
            )

    # ------------------------------------------------------------------ #
    #  Iteration control                                                   #
    # ------------------------------------------------------------------ #

    def get_next_iteration_keywords(
        self,
        current_keywords: List[str],
        context: str = "",
        iteration: int = 1,
    ) -> List[str]:
        """Determine keywords for the next iteration."""
        if iteration == 1:
            return current_keywords
        elif iteration == 2:
            return self.generate_optimized_keywords(
                current_keywords, context, CONFIG.keywords_per_expansion,
            )
        else:
            good_keywords = self.kb.get_good_keywords()
            new_keywords = self.generate_optimized_keywords(
                good_keywords[:5], context, CONFIG.keywords_per_expansion,
            )
            all_keywords = list(set(good_keywords + new_keywords))
            return all_keywords[: CONFIG.keywords_per_expansion]

    def generate_iteration_report(
        self, iteration: int, *, target: int | None = None, total_downloaded: int | None = None,
    ) -> str:
        """Generate a text report for the current iteration."""
        if total_downloaded is None:
            total_downloaded = len(self.evaluator.get_downloaded_images())
        if target is None:
            target = CONFIG.total_images
        total_evaluated = sum(map(is_valid_evaluation, self.evaluator.evaluations.values()))
        good = self.kb.get_good_keywords()
        poor = self.kb.get_poor_keywords()
        pct = (
            total_downloaded / target * 100 if target else 0
        )

        report = (
            f"Iteration Report #{iteration}\n"
            f"========================\n\n"
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"## Download stats\n"
            f"- Total images: {total_downloaded}\n"
            f"- Evaluated: {total_evaluated}\n"
            f"- Target: {target}\n"
            f"- Progress: {pct:.1f}%\n\n"
            f"## Keyword stats\n"
            f"- Good: {len(good)}\n"
            f"- Poor: {len(poor)}\n\n"
            f"## Knowledge base\n"
            f"- Keyword records: {len(self.kb.keywords)}\n"
            f"- Feedback records: {len(self.kb.feedback_history)}\n\n"
            f"## Memory base\n"
            f"- Total memories: {len(self.mb.memories)}\n"
        )

        insights = self.mb.get_keyword_insights()
        if insights.get("frequent_patterns"):
            report += "\n## Frequent keyword patterns\n"
            for pattern in insights["frequent_patterns"][:3]:
                report += (
                    f"- {pattern['content']['pattern']}: "
                    f"{', '.join(pattern['content']['keywords'][:3])}\n"
                )

        return report


# ------------------------------------------------------------------ #
#  Adaptive keyword strategy                                           #
# ------------------------------------------------------------------ #

class AdaptiveKeywordStrategy:
    """Adaptive keyword selection strategy."""

    def __init__(self, feedback_loop: FeedbackLoop):
        self.feedback_loop = feedback_loop
        self.strategy_history: List[Dict] = []

    def select_strategy(
        self, iteration: int, effectiveness_history: List[Dict],
    ) -> str:
        """Select a keyword strategy based on iteration and history."""
        if iteration == 1:
            return "initial"
        if not effectiveness_history:
            return "conservative"

        last = effectiveness_history[-1]
        total = max(1, len(last.get("effectiveness", {})))
        good_ratio = len(last.get("good_keywords", [])) / total

        if good_ratio > 0.7:
            return "aggressive"
        elif good_ratio > 0.4:
            return "balanced"
        else:
            return "conservative"

    def apply_strategy(
        self, strategy: str, keywords: List[str], context: str = "",
    ) -> List[str]:
        """Apply the selected strategy to produce keywords."""
        if strategy == "initial":
            return keywords
        elif strategy == "conservative":
            return self._conservative_expansion(keywords)
        elif strategy == "balanced":
            return self.feedback_loop.generate_optimized_keywords(
                keywords, context, CONFIG.keywords_per_expansion,
            )
        elif strategy == "aggressive":
            return self.feedback_loop.generate_optimized_keywords(
                keywords, context, CONFIG.keywords_per_expansion * 2,
            )
        else:
            return keywords

    @staticmethod
    def _conservative_expansion(keywords: List[str]) -> List[str]:
        """Minimal expansion with safe modifiers."""
        expanded = list(keywords)
        safe_modifiers = ["high quality", "professional", "clean"]
        for kw in keywords[:2]:
            for mod in safe_modifiers[:1]:
                expanded.append(f"{mod} {kw}")
        return expanded[: CONFIG.keywords_per_expansion]

    def record_strategy_result(
        self, strategy: str, keywords: List[str], effectiveness: Dict,
    ):
        """Record the outcome of a strategy for future reference."""
        self.strategy_history.append({
            "strategy": strategy,
            "keywords": keywords,
            "effectiveness": effectiveness,
            "timestamp": datetime.now().isoformat(),
        })
        self.feedback_loop.mb.add_system_insight(
            f"Strategy '{strategy}': {len(effectiveness.get('good_keywords', []))} good keywords",
            f"Keywords used: {', '.join(keywords[:5])}",
        )


# ------------------------------------------------------------------ #
#  Convenience functions                                               #
# ------------------------------------------------------------------ #

def create_feedback_loop(
    knowledge_base: KnowledgeBase,
    memory_base: MemoryBase,
    evaluator: ImageQualityEvaluator,
) -> FeedbackLoop:
    """Create a FeedbackLoop instance."""
    return FeedbackLoop(knowledge_base, memory_base, evaluator)


def run_feedback_iteration(
    feedback_loop: FeedbackLoop,
    keyword_mapping: Dict[str, List[str]],
    iteration: int,
    *,
    target: int | None = None,
    total_downloaded: int | None = None,
    expand: bool = True,
) -> Dict:
    """Run one feedback iteration and return structured results.

    Whether the loop continues is decided solely by
    ProgressManager.should_continue_by_category (per-category targets);
    this function no longer provides a parallel stopping criterion.
    """
    update_result = feedback_loop.evaluate_and_update(keyword_mapping)
    report = feedback_loop.generate_iteration_report(
        iteration, target=target, total_downloaded=total_downloaded,
    )
    next_keywords = list(keyword_mapping)
    if expand:
        next_keywords = feedback_loop.get_next_iteration_keywords(
            next_keywords, iteration=iteration,
        )
    return {
        "update_result": update_result,
        "report": report,
        "next_keywords": next_keywords,
    }
