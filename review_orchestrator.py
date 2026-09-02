"""
Review Orchestrator
====================

Coordinates image quality review workflow, managing the review pipeline.
"""

import logging
from typing import List, Dict

from config import CONFIG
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
        """Process queued low-quality images via the web review UI."""
        if not self.pending_review_images:
            logger.info("No pending reviews.")
            return

        logger.info("Processing %d pending review images...",
                    len(self.pending_review_images))

        if len(self.pending_review_images) > self.max_web_review_count:
            logger.warning(
                "Pending count (%d) exceeds max (%d), selecting lowest scores",
                len(self.pending_review_images), self.max_web_review_count,
            )
            self.pending_review_images.sort(key=lambda x: x.get("score", 0))

        try:
            logger.info("Launching web review interface...")
            deleted_count, errors = self.evaluator.batch_review_low_quality(
                max_review_count=self.max_web_review_count,
            )
            if deleted_count > 0:
                logger.info("Deleted %d low-quality images", deleted_count)
            if errors:
                logger.warning("%d deletions failed", len(errors))
            self.pending_review_images = []

        except Exception as e:
            logger.error("Web review failed: %s (images kept on disk)", e)


# ------------------------------------------------------------------ #
#  Convenience function                                                #
# ------------------------------------------------------------------ #

def create_review_orchestrator(
    evaluator: ImageQualityEvaluator,
) -> ReviewOrchestrator:
    """Create a ReviewOrchestrator instance."""
    return ReviewOrchestrator(evaluator)
