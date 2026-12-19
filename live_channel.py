"""
Live Channel
=============

Thread-safe inbox for human instructions submitted while the crawler
is running (e.g. via the live web console). Instructions are persisted
to JSON so they survive restarts, and consumed by the main loop at
iteration boundaries.
"""

import logging
from typing import Callable, Dict, List, Optional
from pathlib import Path
from datetime import datetime
from threading import Event, Lock

from config import CONFIG
from storage import get_storage

logger = logging.getLogger(__name__)


class LiveChannel:
    """Persistent, thread-safe instruction inbox."""

    def __init__(self, knowledge_base_dir: str = None):
        self.kb_dir = Path(knowledge_base_dir or CONFIG.knowledge_base_dir)
        self.kb_dir.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        # Wake the consumer during a pause or an interruptible quota wait.
        self.wakeup = Event()
        self.wakeup.set()  # read persisted instructions once on startup

    # ------------------------------------------------------------------ #
    #  Persistence helpers                                                 #
    # ------------------------------------------------------------------ #

    def _load(self) -> List[Dict]:
        """Load instruction list from the storage backend."""
        data = get_storage().load_document("live_instructions", [])
        return data if isinstance(data, list) else []

    def _save(self, items: List[Dict]):
        """Write instruction list to the storage backend."""
        get_storage().save_document("live_instructions", items)

    # ------------------------------------------------------------------ #
    #  Public API                                                          #
    # ------------------------------------------------------------------ #

    def submit(self, text: str, source: str = "web") -> Optional[int]:
        """
        Submit a new instruction.

        Args:
            text: Natural-language instruction from the human.
            source: Submission source tag (e.g. "web", "cli").

        Returns:
            Instruction id, or None when text is empty.
        """
        text = (text or "").strip()
        if not text:
            return None

        with self._lock:
            items = self._load()
            next_id = max((i.get("id", 0) for i in items), default=0) + 1
            items.append({
                "id": next_id,
                "text": text,
                "source": source,
                "submitted_at": datetime.now().isoformat(),
                "status": "pending",
            })
            self._save(items)
            self.wakeup.set()

        logger.info("[LiveChannel] Instruction #%d received (%s): %s",
                    next_id, source, text[:80])
        return next_id

    def drain_pending(self, match: Callable[[str], bool] | None = None) -> List[Dict]:
        """
        Take out matching pending instructions and mark them consumed.

        Returns:
            List of instruction dicts that were pending.
        """
        with self._lock:
            items = self._load()
            pending = [
                i for i in items if i.get("status") == "pending"
                and (match is None or match(i.get("text", "")))
            ]
            self.wakeup.clear()
            if not pending:
                return []

            now = datetime.now().isoformat()
            pending_ids = {i["id"] for i in pending}
            for item in items:
                if item["id"] in pending_ids:
                    item["status"] = "consumed"
                    item["consumed_at"] = now
            self._save(items)

        logger.info("[LiveChannel] Drained %d pending instruction(s)",
                    len(pending))
        return pending

    def get_history(self, limit: int = 20) -> List[Dict]:
        """Return the most recent instructions (newest first)."""
        with self._lock:
            items = self._load()
        return list(reversed(items))[:limit]

    def pending_count(self) -> int:
        """Number of instructions not yet consumed."""
        with self._lock:
            items = self._load()
        return sum(1 for i in items if i.get("status") == "pending")


def create_live_channel(knowledge_base_dir: str = None) -> LiveChannel:
    return LiveChannel(knowledge_base_dir)
