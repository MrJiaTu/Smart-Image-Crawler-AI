"""
Keyword Manager
================

Handles keyword strategy, category management, and keyword generation.
"""

import logging
from typing import List, Dict, Tuple

from config import CONFIG
from feedback_loop import (
    FeedbackLoop, AdaptiveKeywordStrategy, heuristic_expand_keywords,
)

logger = logging.getLogger(__name__)


class KeywordManager:
    """Manages keywords, categories, and selection strategies."""

    def __init__(self, feedback_loop: FeedbackLoop):
        self.feedback_loop = feedback_loop
        self.keyword_strategy = AdaptiveKeywordStrategy(feedback_loop)

        # Keyword state
        self.keyword_to_category: Dict[str, str] = {}
        self.categories: Dict[str, List[str]] = {}
        self.used_keywords: List[str] = []
        self.keyword_duplicate_rates: Dict[str, Dict] = {}

    def set_categories(self, categories: Dict[str, List[str]]) -> None:
        """Set category information and build keyword-to-category mapping."""
        self.categories = categories
        for category, keywords in categories.items():
            for kw in keywords:
                self.keyword_to_category[kw.lower()] = category

    def update_keyword_category_mapping(
        self, new_keywords: List[str],
        original_keywords: List[str] = None,
    ) -> None:
        """Assign categories to newly generated keywords."""
        category = None
        if original_keywords:
            category_counts: Dict[str, int] = {}
            for kw in original_keywords:
                cat = self.keyword_to_category.get(kw.lower())
                if cat:
                    category_counts[cat] = category_counts.get(cat, 0) + 1
            if category_counts:
                category = max(
                    category_counts.items(), key=lambda x: x[1],
                )[0]

        if not category:
            category = "uncategorized"

        for kw in new_keywords:
            if kw.lower() not in self.keyword_to_category:
                self.keyword_to_category[kw.lower()] = category

        logger.info("Mapped %d new keywords -> %s", len(new_keywords), category)

    def generate_category_keywords(
        self, category: str, existing_keywords: List[str],
        num_keywords: int = 5,
        category_download_counts: Dict = None,
        global_downloaded_ids: set = None,
        target_count: int = None,
    ) -> List[str]:
        """
        Generate new keywords for a specific category using LLM.

        Falls back to heuristic generation if LLM is unavailable.
        """
        cat_initial_kws = self.categories.get(category, [])

        all_existing = {kw.lower() for kw in existing_keywords}
        all_existing.update(kw.lower() for kw in cat_initial_kws)
        all_existing.update(kw.lower() for kw in self.used_keywords)

        cat_data = (
            category_download_counts.get(
                category, {"total": 0, "keywords": {}}
            )
            if category_download_counts
            else {"total": 0, "keywords": {}}
        )
        current_count = cat_data.get("total", 0)
        target_count = target_count or CONFIG.images_per_category
        progress_ratio = current_count / target_count if target_count > 0 else 0

        # Keyword quality uses the knowledge base as the single ledger (auto-evaluation and manual marks both write to KB)
        poor_set = {kw.lower() for kw in self.feedback_loop.kb.get_poor_keywords()}
        poor_list = [
            kw for kw in poor_set
            if self.keyword_to_category.get(kw) == category
        ]

        kw_effects: List[str] = []
        for kw, stats in self.keyword_duplicate_rates.items():
            kw_cat = self.keyword_to_category.get(kw.lower(), "")
            if kw_cat == category:
                kw_effects.append(
                    f"  - {kw}: downloaded {stats.get('downloaded', 0)}, "
                    f"dup rate {stats.get('rate', 0):.0%}"
                )

        global_count = len(global_downloaded_ids) if global_downloaded_ids else 0

        context = (
            f"Generate search keywords for image category '{category}'.\n\n"
            f"Current status:\n"
            f"- Progress: {current_count}/{target_count} ({progress_ratio:.1%})\n"
            f"- Used keywords: {len(all_existing)}\n"
            f"- Global downloaded images: {global_count}\n\n"
            f"Keyword history for this category:\n"
            f"{chr(10).join(kw_effects[:15]) if kw_effects else '  No history'}\n\n"
            f"Poor keywords (dup rate >50%, avoid synonyms):\n"
            f"{', '.join(poor_list[:15]) if poor_list else '  None'}\n\n"
            f"Strategy:\n"
            f"1. {global_count} images already downloaded; generic keywords are mostly exhausted\n"
            f"2. If progress <50%: use niche, specific keyword combinations\n"
            f"3. If progress >50%: use very unique, long-tail keywords\n"
            f"4. Never use synonyms of poor keywords\n"
            f"5. Reference good keyword patterns but create entirely different variants\n"
            f"6. Each keyword should be 2-4 English words\n"
            f"7. Try different angles: season, weather, time, emotion, "
            f"photography style, specific locations\n"
            f"8. Generate keywords completely different from existing ones"
        )

        try:
            new_kws = self.feedback_loop.generate_optimized_keywords(
                cat_initial_kws[:3],
                context=context,
                num_keywords=num_keywords * 3,
            )
            filtered = [
                kw for kw in new_kws if kw.lower() not in all_existing
            ]
            if len(filtered) < num_keywords:
                backup = self._generate_backup_keywords(
                    category, existing_keywords,
                    num_keywords - len(filtered),
                )
                filtered.extend(backup)

            return filtered[:num_keywords]

        except Exception as e:
            logger.error("Keyword generation failed: %s", e)
            return self._generate_backup_keywords(
                category, existing_keywords, num_keywords,
            )

    def _generate_backup_keywords(
        self, category: str, existing_keywords: List[str],
        num_keywords: int,
    ) -> List[str]:
        """Heuristic keyword generation when LLM is unavailable."""
        cat_initial_kws = self.categories.get(category, [])
        all_existing = {kw.lower() for kw in existing_keywords}
        all_existing.update(kw.lower() for kw in self.used_keywords)

        backup = heuristic_expand_keywords(
            cat_initial_kws[:5], num_keywords,
            modifiers=[
                "high quality", "professional", "beautiful", "stunning",
                "magnificent", "serene", "peaceful", "vibrant", "colorful",
                "dramatic", "close-up", "wide angle", "aerial view",
                "panoramic", "macro",
            ],
            scene_words=["morning", "evening", "sunset"],
        )
        return [kw for kw in backup if kw.lower() not in all_existing][:num_keywords]

    # ------------------------------------------------------------------ #
    #  Strategy delegation                                                 #
    # ------------------------------------------------------------------ #

    def select_strategy(
        self, iteration: int, effectiveness_history: List[Dict],
    ) -> str:
        return self.keyword_strategy.select_strategy(
            iteration, effectiveness_history,
        )

    def apply_strategy(self, strategy: str, keywords: List[str]) -> List[str]:
        return self.keyword_strategy.apply_strategy(strategy, keywords)

    # ------------------------------------------------------------------ #
    #  State mutations                                                      #
    # ------------------------------------------------------------------ #

    def update_keyword_duplicate_rate(
        self, keyword: str, downloaded: int,
        duplicates: int, total_searched: int,
    ) -> None:
        """Update cumulative duplicate rate for a keyword."""
        rate = duplicates / total_searched if total_searched > 0 else 0

        if keyword in self.keyword_duplicate_rates:
            old = self.keyword_duplicate_rates[keyword]
            new_dl = old["downloaded"] + downloaded
            new_dup = old["duplicates"] + duplicates
            new_ts = old["total_searched"] + total_searched
            new_rate = new_dup / new_ts if new_ts > 0 else 0
            self.keyword_duplicate_rates[keyword] = {
                "downloaded": new_dl, "duplicates": new_dup,
                "total_searched": new_ts, "rate": new_rate,
            }
        else:
            self.keyword_duplicate_rates[keyword] = {
                "downloaded": downloaded, "duplicates": duplicates,
                "total_searched": total_searched, "rate": rate,
            }

    def add_used_keyword(self, keyword: str) -> None:
        if keyword not in self.used_keywords:
            self.used_keywords.append(keyword)

    # ------------------------------------------------------------------ #
    #  Serialisation helpers                                               #
    # ------------------------------------------------------------------ #

    def get_effectiveness_data(self) -> Dict:
        return {
            "keyword_to_category": self.keyword_to_category,
            "categories": self.categories,
            "used_keywords": self.used_keywords,
            "keyword_duplicate_rates": self.keyword_duplicate_rates,
        }

    def load_effectiveness_data(self, data: Dict) -> None:
        self.keyword_to_category = data.get("keyword_to_category", {})
        self.categories = data.get("categories", {})
        self.used_keywords = data.get("used_keywords", [])
        self.keyword_duplicate_rates = data.get("keyword_duplicate_rates", {})


# ------------------------------------------------------------------ #
#  Convenience function                                                #
# ------------------------------------------------------------------ #

def create_keyword_manager(feedback_loop: FeedbackLoop) -> KeywordManager:
    return KeywordManager(feedback_loop)
