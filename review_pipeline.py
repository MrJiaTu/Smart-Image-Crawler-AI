"""Overlap vision work with downloads, keeping state changes on the caller."""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import cached_property
from pathlib import Path

from config import CONFIG
from image_evaluator import is_active_image, is_valid_evaluation


class ReviewPipeline:
    """Bound the active set. Only the controller accesses the progress ledger.

    A checkpoint may also include the unsubmitted tail of the current sample.
    Those entries are restored on the next run, without sampling a second time.
    """

    def __init__(self, evaluator, progress, on_results):
        self.evaluator = evaluator
        self.pending = progress.pending_samples
        self.paused_categories = progress.paused_review_categories
        self.on_results = on_results
        self.capacity = max(1, CONFIG.review_queue_capacity)
        self.workers = min(self.capacity, max(1, CONFIG.eval_max_concurrent))
        self.pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="review")
        self.waiting = deque()
        self.running = {}
        self.completed = {}

    @cached_property
    def client(self):
        """Probe once per iteration, even when no model is available."""
        return self.evaluator.evaluator

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self.drain()
        finally:
            # On stop, keep unstarted samples in pending. An in-flight grade
            # still belongs to this task and must be saved before returning.
            self.pool.shutdown(wait=True)
            self._collect()
            self.flush()

    def _collect(self, block=False):
        if self.running:
            done, _ = wait(self.running, timeout=0.2 if block else 0,
                           return_when=FIRST_COMPLETED)
            for future in done:
                name = self.running.pop(future)
                self.completed[name] = future.result()

    def flush(self):
        if self.completed:
            self.evaluator.record_results(self.completed)
            for name in self.completed:
                del self.pending[name]
            self.on_results(self.completed)
            self.completed.clear()

    def pump(self, block=False):
        """Called from the main thread between downloads and during waits."""
        self._collect(block)
        if len(self.completed) >= self.capacity:
            self.flush()
        if self.evaluator.should_stop():
            return True
        while self.waiting and len(self.running) < self.workers:
            name = self.waiting.popleft()
            category, keyword = self.pending[name]
            path = self.evaluator.output_dir / category / name
            if (category in self.paused_categories or Path(name).name != name
                    or not is_active_image(path, self.evaluator.output_dir)
                    or is_valid_evaluation(self.evaluator.evaluations.get(name))):
                del self.pending[name]
                continue
            future = self.pool.submit(
                self.evaluator._evaluate_single_image, path, keyword, category, self.client,
            )
            self.running[future] = name
        return False

    def wait_for_space(self):
        while len(self.waiting) + len(self.running) >= self.capacity:
            if self.pump(block=True):
                return True
        return False

    def enqueue(self, paths, keyword, category):
        names = []
        for path in paths:
            if path.name not in self.pending:
                self.pending[path.name] = (category, keyword)
                names.append(path.name)
        self._schedule(names)

    def restore(self):
        self._schedule(list(self.pending))

    def _schedule(self, names):
        for name in names:
            if self.wait_for_space():
                return
            self.waiting.append(name)
            if self.pump():
                return

    def drain(self):
        while self.waiting or self.running:
            if self.pump(block=True):
                break
        self.flush()
