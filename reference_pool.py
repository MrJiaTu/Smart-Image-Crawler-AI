"""
Reference Pool
===============

Manages human-approved reference images used as few-shot anchors during
quality evaluation. Images are copied into `<output_dir>/.references/`
so they survive later cleanup of download directories.
"""

import os
import shutil
import logging
from typing import Dict, List, Optional
from pathlib import Path
from datetime import datetime
from threading import Lock

from config import CONFIG
from storage import get_storage

logger = logging.getLogger(__name__)


class ReferencePool:
    """Pool of human-approved reference images."""

    def __init__(self, output_dir: str = None):
        base = Path(output_dir or CONFIG.output_dir)
        self.pool_dir = base / ".references"
        self.pool_dir.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()

    # ------------------------------------------------------------------ #
    #  Persistence helpers                                                 #
    # ------------------------------------------------------------------ #

    def _load(self) -> List[Dict]:
        """Load reference metadata from the storage backend."""
        data = get_storage().load_document("references", [])
        return data if isinstance(data, list) else []

    def _save(self, items: List[Dict]):
        """Write reference metadata to the storage backend."""
        get_storage().save_document("references", items)

    # ------------------------------------------------------------------ #
    #  Public API                                                          #
    # ------------------------------------------------------------------ #

    def add_reference(
        self, source_path: str, category: str = "",
    ) -> Optional[Dict]:
        """
        Copy an image into the pool and record its metadata.

        Args:
            source_path: Path of the downloaded image.
            category: Category the image belongs to.

        Returns:
            Metadata dict of the added reference, or None on failure.
        """
        source = Path(source_path)
        if not source.exists():
            logger.warning("Reference source not found: %s", source_path)
            return None

        with self._lock:
            items = self._load()
            if any(i.get("filename") == source.name for i in items):
                logger.info("Reference already exists: %s", source.name)
                return next(
                    i for i in items if i.get("filename") == source.name
                )

            # Avoid overwriting an existing pool file with the same stem
            target = self.pool_dir / source.name
            if target.exists():
                target = self.pool_dir / f"{source.stem}_{len(items)}{source.suffix}"

            try:
                shutil.copy2(source, target)
            except OSError as e:
                logger.error("Failed to copy reference %s: %s", source.name, e)
                return None

            entry = {
                "filename": target.name,
                "source_path": str(source),
                "category": category,
                "added_at": datetime.now().isoformat(),
            }
            items.append(entry)
            self._save(items)

        logger.info("[ReferencePool] Added reference: %s (%s)",
                    target.name, category or "uncategorised")
        return entry

    def remove_reference(self, filename: str) -> bool:
        """Remove a reference from the pool (file + metadata)."""
        with self._lock:
            items = self._load()
            kept = [i for i in items if i.get("filename") != filename]
            if len(kept) == len(items):
                return False
            self._save(kept)

        file_path = self.pool_dir / filename
        try:
            if file_path.exists():
                file_path.unlink()
        except OSError as e:
            logger.warning("Failed to delete reference file %s: %s",
                           filename, e)

        logger.info("[ReferencePool] Removed reference: %s", filename)
        return True

    def list_references(self) -> List[Dict]:
        """Return metadata of references whose files still exist."""
        with self._lock:
            items = self._load()
        return [
            i for i in items
            if (self.pool_dir / i.get("filename", "")).exists()
        ]

    def get_reference_paths(self, limit: int = 3) -> List[Path]:
        """
        Existing reference image paths for evaluation anchoring.

        Args:
            limit: Max number of references to send per evaluation.
        """
        paths = [
            self.pool_dir / i["filename"]
            for i in self.list_references()
        ]
        return paths[:limit]


def create_reference_pool(output_dir: str = None) -> ReferencePool:
    return ReferencePool(output_dir)
