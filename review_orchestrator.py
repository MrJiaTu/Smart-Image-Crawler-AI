"""
Review Orchestrator
====================

Coordinates image quality review workflow, managing the review pipeline.
"""

import logging
from typing import List, Dict

from image_evaluator import ImageQualityEvaluator

logger = logging.getLogger(__name__)


class ReviewOrchestrator:
    """Orchestrates image quality review and low-quality image handling."""

    def __init__(self, evaluator: ImageQualityEvaluator):
        """
        Args:
            evaluator: ImageQualityEvaluator instance for quality assessment.
        """
        self.evaluator = evaluator
        self.pending_review_images: List[Dict] = []
        self.max_web_review_count: int = 50

    def process_pending_reviews(self) -> None:
        """Apply the configured review policy to pending low-quality images."""
        if not self.pending_review_images:
            logger.info("No pending reviews.")
            return

        logger.info("Processing %d pending review images...",
                    len(self.pending_review_images))

        try:
            removed, errors = self.evaluator.batch_review_low_quality(
                max_review_count=self.max_web_review_count,
            )
            if removed:
                logger.info("Removed %d low-quality images from the active library", removed)
            for error in errors:
                logger.warning("Review failed: %s", error)
            self.pending_review_images = []
        except Exception as exc:
            logger.error("Review processing failed: %s", exc)


# ------------------------------------------------------------------ #
#  Convenience function                                                #
# ------------------------------------------------------------------ #

def create_review_orchestrator(
    evaluator: ImageQualityEvaluator,
) -> ReviewOrchestrator:
    """Create a ReviewOrchestrator instance."""
    return ReviewOrchestrator(evaluator)
