"""
Knowledge Base and Memory Base
================================

Records keyword effectiveness feedback, persisting it as a knowledge base
and memory base for optimising future keyword expansion and image search.
"""

import uuid
import logging
from contextlib import contextmanager
from typing import List, Dict
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass, asdict, field

from config import CONFIG
from storage import get_storage

logger = logging.getLogger(__name__)


@dataclass
class KeywordRecord:
    """Persistent record for a single keyword."""
    keyword: str
    platform: str = "unknown"
    total_images: int = 0
    downloaded_images: int = 0
    evaluated_images: int = 0
    average_score: float = 0.0
    low_quality_count: int = 0
    success_rate: float = 0.0
    first_used: str = ""
    last_used: str = ""
    usage_count: int = 0
    effectiveness: str = "unknown"  # good / poor / unknown
    manually_marked: bool = False
    tags: List[str] = field(default_factory=list)
    notes: str = ""

    def __post_init__(self):
        if not self.first_used:
            self.first_used = datetime.now().isoformat()
        if not self.last_used:
            self.last_used = self.first_used


class KnowledgeBase:
    """Knowledge base manager for keyword records."""

    def __init__(self, knowledge_base_dir: str = None):
        self.knowledge_base_dir = Path(
            knowledge_base_dir or CONFIG.knowledge_base_dir
        )
        self.knowledge_base_dir.mkdir(exist_ok=True)

        self.keywords: Dict[str, KeywordRecord] = self._load_keywords()
        self.feedback_history: List[Dict] = self._load_feedback()

        # Deferred-persistence state: inside batch() mutations only mark the
        # keywords document dirty; a single flush happens on context exit
        self._keywords_dirty = False
        self._batch_depth = 0

    # ------------------------------------------------------------------ #
    #  Persistence                                                         #
    # ------------------------------------------------------------------ #

    def _load_keywords(self) -> Dict[str, KeywordRecord]:
        data = get_storage().load_document("keywords", {})
        if not isinstance(data, dict):
            return {}
        keywords: Dict[str, KeywordRecord] = {}
        for key, value in data.items():
            if isinstance(value, dict):
                try:
                    keywords[key] = KeywordRecord(**value)
                except TypeError:
                    logger.warning("Skip malformed keyword record: %s", key)
            else:
                keywords[key] = value  # legacy format
        return keywords

    def _load_feedback(self) -> List[Dict]:
        data = get_storage().load_document("feedback", [])
        return data if isinstance(data, list) else []

    def _save_keywords(self):
        data = {}
        for key, record in self.keywords.items():
            data[key] = asdict(record) if isinstance(record, KeywordRecord) else record
        get_storage().save_document("keywords", data)

    def _save_feedback(self):
        get_storage().save_document("feedback", self.feedback_history)

    @contextmanager
    def batch(self):
        """Batch-update context: mutations stay in memory, one flush on exit.

        Loop callers (feedback cycle) wrap their whole loop in this context
        to avoid O(N) write amplification where every single keyword update
        re-serialised and re-wrote the full keywords document. Nestable;
        the flush happens only when the outermost context exits (also on
        exceptions, via finally).
        """
        self._batch_depth += 1
        try:
            yield
        finally:
            self._batch_depth -= 1
            if self._batch_depth == 0:
                self.flush_keywords()

    def flush_keywords(self):
        """Persist keyword records if a mutation is pending."""
        if self._keywords_dirty:
            self._save_keywords()
            self._keywords_dirty = False
            logger.info("Knowledge base flushed: %d keyword records",
                        len(self.keywords))

    def _mark_keywords_dirty(self):
        """Mark dirty: persist immediately outside a batch, defer inside one."""
        self._keywords_dirty = True
        if self._batch_depth == 0:
            self.flush_keywords()

    def reset(self):
        """Clear keyword / feedback records (called when a new task starts).

        If keyword effectiveness records from previous tasks linger across
        tasks, they get injected into the new task's keyword expansion
        context and skew the keyword direction; only this module's own
        persisted documents are removed, other data (e.g. live_instructions)
        is untouched.
        """
        self.keywords = {}
        self.feedback_history = []
        storage = get_storage()
        storage.delete_document("keywords")
        storage.delete_document("feedback")
        logger.info("Knowledge base reset: cleared keywords/feedback records")

    # ------------------------------------------------------------------ #
    #  Keyword management                                                  #
    # ------------------------------------------------------------------ #

    def add_keyword(
        self, keyword: str, platform: str = "unknown",
        tags: List[str] = None,
    ) -> KeywordRecord:
        """Add or update a keyword record."""
        key = keyword.lower().strip()
        if key in self.keywords:
            record = self.keywords[key]
            record.usage_count += 1
            record.last_used = datetime.now().isoformat()
            if tags:
                record.tags = list(set(record.tags + tags))
        else:
            record = KeywordRecord(
                keyword=keyword, platform=platform, tags=tags or [],
            )
            self.keywords[key] = record

        self._mark_keywords_dirty()
        return record

    def update_keyword_stats(self, keyword: str, stats: Dict):
        """Update statistical data for a keyword."""
        key = keyword.lower().strip()
        if key not in self.keywords:
            self.add_keyword(keyword)

        record = self.keywords[key]
        for field_name in (
            "total_images", "downloaded_images", "evaluated_images",
            "average_score", "low_quality_count",
        ):
            if field_name in stats:
                setattr(record, field_name, stats[field_name])

        if record.total_images > 0:
            record.success_rate = record.downloaded_images / record.total_images

        if not record.manually_marked:
            # A legacy fallback may have marked this keyword poor. Clear
            # automatic marks when recomputation finds no genuine scores.
            record.effectiveness = (
                "unknown" if not record.evaluated_images else
                "good" if record.average_score >= CONFIG.min_quality_score else "poor"
            )

        self._mark_keywords_dirty()

    def get_keyword_effectiveness(self, keyword: str) -> str:
        key = keyword.lower().strip()
        if key in self.keywords:
            return self.keywords[key].effectiveness
        return "unknown"

    def mark_keyword_effectiveness(self, keyword: str, effectiveness: str):
        """Manually mark keyword effectiveness (e.g. a live-console directive marking poor).

        This knowledge base is the single ledger for keyword effectiveness:
        both automatic evaluation (update_keyword_stats) and manual marks
        write here; download filtering and keyword expansion context read
        from this ledger.
        """
        key = keyword.lower().strip()
        if key not in self.keywords:
            self.keywords[key] = KeywordRecord(keyword=keyword)
        self.keywords[key].effectiveness = effectiveness
        self.keywords[key].manually_marked = True
        self.keywords[key].last_used = datetime.now().isoformat()
        self._mark_keywords_dirty()

    def remove_keyword(self, keyword: str):
        """Remove a keyword record (clears stale marks when a human directive re-enables the keyword)."""
        key = keyword.lower().strip()
        if key in self.keywords:
            del self.keywords[key]
            self._mark_keywords_dirty()

    def get_good_keywords(self, platform: str = None) -> List[str]:
        return [
            r.keyword for r in self.keywords.values()
            if r.effectiveness == "good"
            and (platform is None or r.platform == platform)
        ]

    def get_poor_keywords(self, platform: str = None) -> List[str]:
        return [
            r.keyword for r in self.keywords.values()
            if r.effectiveness == "poor"
            and (platform is None or r.platform == platform)
        ]

    # ------------------------------------------------------------------ #
    #  Feedback                                                            #
    # ------------------------------------------------------------------ #

    # Cap so the feedback document cannot grow unbounded during long runs;
    # only the most recent entries matter for keyword expansion context
    _FEEDBACK_HISTORY_LIMIT = 50

    def add_feedback(self, feedback: Dict):
        feedback["timestamp"] = datetime.now().isoformat()
        self.feedback_history.append(feedback)
        if len(self.feedback_history) > self._FEEDBACK_HISTORY_LIMIT:
            self.feedback_history = \
                self.feedback_history[-self._FEEDBACK_HISTORY_LIMIT:]
        self._save_feedback()

    def generate_report(self) -> str:
        """Generate a human-readable knowledge base report."""
        total = len(self.keywords)
        good = self.get_good_keywords()
        poor = self.get_poor_keywords()
        unknown_count = total - len(good) - len(poor)

        report = (
            f"Knowledge Base Report\n"
            f"=====================\n\n"
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"## Keyword stats\n"
            f"- Total: {total}\n"
            f"- Good: {len(good)}\n"
            f"- Poor: {len(poor)}\n"
            f"- Unevaluated: {unknown_count}\n\n"
            f"## Good keywords\n"
        )
        for kw in good[:10]:
            rec = self.keywords[kw.lower()]
            report += f"- {kw} (avg: {rec.average_score:.1f}, uses: {rec.usage_count})\n"
        if len(good) > 10:
            report += f"... and {len(good) - 10} more\n"

        report += "\n## Poor keywords\n"
        for kw in poor[:10]:
            rec = self.keywords[kw.lower()]
            report += f"- {kw} (avg: {rec.average_score:.1f}, uses: {rec.usage_count})\n"
        if len(poor) > 10:
            report += f"... and {len(poor) - 10} more\n"

        return report


# ------------------------------------------------------------------ #
#  Memory Base                                                         #
# ------------------------------------------------------------------ #

class MemoryBase:
    """Memory base for storing patterns, insights, and user preferences."""

    def __init__(self, knowledge_base_dir: str = None):
        self.knowledge_base_dir = Path(
            knowledge_base_dir or CONFIG.knowledge_base_dir
        )
        self.knowledge_base_dir.mkdir(exist_ok=True)
        self.memories: List[Dict] = self._load_memories()

    def _load_memories(self) -> List[Dict]:
        data = get_storage().load_document("memory", [])
        return data if isinstance(data, list) else []

    def _save_memories(self):
        get_storage().save_document("memory", self.memories)

    def reset(self):
        """Clear all memory entries (called when a new task starts).

        Keyword patterns (keyword_pattern) accumulated by previous tasks get
        injected into the new task's keyword generation context; lingering
        across tasks would disturb the keyword direction of the new requirement.
        """
        self.memories = []
        get_storage().delete_document("memory")
        logger.info("Memory base reset: cleared all memory entries")

    def add_memory(
        self, memory_type: str, content: Dict, importance: int = 5,
    ) -> Dict:
        """Add a new memory entry."""
        memory = {
            "id": f"memory_{uuid.uuid4().hex[:12]}",
            "type": memory_type,
            "content": content,
            "importance": importance,
            "created_at": datetime.now().isoformat(),
            "access_count": 0,
            "last_accessed": None,
        }
        self.memories.append(memory)
        self._save_memories()
        return memory

    def get_memories(
        self, memory_type: str = None, min_importance: int = 1,
    ) -> List[Dict]:
        """Get memories, optionally filtered by type and importance."""
        filtered = [
            m for m in self.memories
            if (memory_type is None or m["type"] == memory_type)
            and m["importance"] >= min_importance
        ]
        filtered.sort(key=lambda x: x["importance"], reverse=True)
        return filtered

    def access_memory(self, memory_id: str):
        """Record an access to a memory entry."""
        for m in self.memories:
            if m["id"] == memory_id:
                m["access_count"] += 1
                m["last_accessed"] = datetime.now().isoformat()
                self._save_memories()
                break

    def get_keyword_insights(self) -> Dict:
        """Return keyword pattern insights sorted by frequency and recency."""
        patterns = self.get_memories("keyword_pattern")
        frequent = sorted(patterns, key=lambda x: x["access_count"], reverse=True)
        recent = sorted(patterns, key=lambda x: x["created_at"], reverse=True)
        return {
            "total_patterns": len(patterns),
            "frequent_patterns": frequent[:5],
            "recent_patterns": recent[:5],
        }

    def add_keyword_pattern(
        self, pattern: str, keywords: List[str], effectiveness: str,
    ):
        self.add_memory(
            "keyword_pattern",
            {"pattern": pattern, "keywords": keywords, "effectiveness": effectiveness},
            importance=7 if effectiveness == "good" else 4,
        )

    def add_system_insight(self, insight: str, context: str = ""):
        self.add_memory(
            "system_insight",
            {"insight": insight, "context": context},
            importance=6,
        )

    def generate_memory_report(self) -> str:
        """Generate a human-readable memory report."""
        total = len(self.memories)
        type_counts: Dict[str, int] = {}
        for m in self.memories:
            t = m["type"]
            type_counts[t] = type_counts.get(t, 0) + 1

        report = (
            f"Memory Base Report\n"
            f"==================\n\n"
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"## Statistics\n"
            f"- Total memories: {total}\n"
            f"- By type:\n"
        )
        for t, count in type_counts.items():
            report += f"  - {t}: {count}\n"

        report += "\n## Recent memories\n"
        recent = sorted(
            self.memories, key=lambda x: x["created_at"], reverse=True,
        )[:5]
        for m in recent:
            content = m["content"]
            text = content.get(
                "pattern", content.get("insight", "N/A")
            )
            report += f"- [{m['type']}] {text}\n"

        return report


# ------------------------------------------------------------------ #
#  Convenience functions                                               #
# ------------------------------------------------------------------ #

def create_knowledge_base(knowledge_base_dir: str = None) -> KnowledgeBase:
    return KnowledgeBase(knowledge_base_dir)


def create_memory_base(knowledge_base_dir: str = None) -> MemoryBase:
    return MemoryBase(knowledge_base_dir)
