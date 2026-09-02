"""
Live Console
=============

Background-thread Flask console that stays up while the crawler runs,
allowing humans to inject requirement/criteria changes as a natural
language conversation without pausing downloads.

Routes:
    GET  /                  Control panel page
    POST /api/chat          Submit a natural-language instruction
    GET  /api/state         Current crawler snapshot (progress, criteria...)
    GET  /api/history       Instruction history
    GET  /api/images        Recent downloaded images (gallery)
    POST /api/reference     Mark a downloaded image as reference
    GET  /api/references    List reference pool entries
    POST /api/reference/remove  Remove a reference from the pool
    GET  /api/understanding/report   Requirement-understanding report review
    POST /api/understanding/review   Submit review decision (accept/skip)
    GET  /files/<path>      Serve image files under the output directory
"""

import logging
import threading
from collections import deque
from datetime import datetime
from typing import Callable, Optional
from pathlib import Path

from config import CONFIG

logger = logging.getLogger(__name__)

try:
    from flask import (
        Flask, render_template, request, jsonify, send_from_directory,
    )
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False


TEMPLATE_DIR = Path(__file__).parent / "templates"

# Frontend polling endpoints: excluded from the generic werkzeug access log;
# each endpoint prints its own dedicated log and keeps its own access memory,
# avoiding a noisy mixed log stream
POLLING_ENDPOINTS = (
    "/api/state", "/api/history", "/api/images", "/api/references",
    "/api/understanding/report",
)


class _PollingLogFilter(logging.Filter):
    """Drop werkzeug access-log lines of polling endpoints."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not any(ep in message for ep in POLLING_ENDPOINTS)


class LiveConsole:
    """Resident web console running in a daemon background thread."""

    def __init__(
        self,
        channel,
        crawler_getter: Callable,
        port: int = None,
    ):
        """
        Args:
            channel: LiveChannel instance for instruction submission.
            crawler_getter: Callable returning the crawler (deferred
                binding avoids circular references at init time).
            port: Console port (default from CONFIG).
        """
        if not FLASK_AVAILABLE:
            raise ImportError(
                "Flask not installed. Install with: pip install flask"
            )

        self.channel = channel
        self.crawler_getter = crawler_getter
        self.port = port or CONFIG.live_console_port
        self.app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
        self._thread: Optional[threading.Thread] = None

        # Per-endpoint access memory: timestamp + returned item count + total hits
        self.access_memory = {
            "images": deque(maxlen=50),
            "references": deque(maxlen=50),
        }
        self.access_counts = {"images": 0, "references": 0}
        self._last_logged_count = {"images": None, "references": None}

        # Polling endpoints bypass the generic werkzeug access log
        logging.getLogger("werkzeug").addFilter(_PollingLogFilter())

        self._setup_routes()

    # ------------------------------------------------------------------ #
    #  Per-endpoint logging & memory                                        #
    # ------------------------------------------------------------------ #

    def _record_access(self, endpoint: str, count: int, detail: str):
        """Log and remember one endpoint access separately."""
        self.access_counts[endpoint] += 1
        self.access_memory[endpoint].append({
            "time": datetime.now().isoformat(timespec="seconds"),
            "count": count,
        })
        # Frequent polling: log INFO only when the returned count changes,
        # otherwise downgrade to DEBUG
        if self._last_logged_count[endpoint] != count:
            self._last_logged_count[endpoint] = count
            logger.info("[LiveConsole][%s] %s (total accesses: %d)",
                        endpoint, detail, self.access_counts[endpoint])
        else:
            logger.debug("[LiveConsole][%s] %s", endpoint, detail)

    def get_access_summary(self) -> dict:
        """Per-endpoint access summary (counts + recent history)."""
        return {
            endpoint: {
                "total": self.access_counts[endpoint],
                "recent": list(self.access_memory[endpoint])[-10:],
            }
            for endpoint in self.access_memory
        }

    # ------------------------------------------------------------------ #
    #  Routes                                                              #
    # ------------------------------------------------------------------ #

    def _setup_routes(self):
        """Register Flask routes."""

        @self.app.route("/")
        def index():
            return render_template("live_console.html")

        @self.app.route("/api/chat", methods=["POST"])
        def chat():
            data = request.get_json(silent=True) or {}
            message = str(data.get("message", "")).strip()
            if not message:
                return jsonify({
                    "success": False, "error": "message is empty",
                }), 400

            instruction_id = self.channel.submit(message, source="web")
            return jsonify({
                "success": True,
                "id": instruction_id,
                "reply": "已收到，将在下一个检查点生效（审核标准即时生效）",
            })

        @self.app.route("/api/state")
        def state():
            crawler = self.crawler_getter()
            if crawler is None:
                return jsonify({"ready": False})
            try:
                snapshot = crawler.get_status_snapshot()
                snapshot["ready"] = True
                snapshot["access"] = self.get_access_summary()
                return jsonify(snapshot)
            except Exception as e:
                logger.error("Snapshot failed: %s", e)
                return jsonify({"ready": False, "error": str(e)}), 500

        @self.app.route("/api/history")
        def history():
            return jsonify({
                "success": True,
                "items": self.channel.get_history(limit=30),
            })

        @self.app.route("/files/<path:relpath>")
        def serve_file(relpath):
            """Serve images from inside the output directory only."""
            base = Path(CONFIG.output_dir).resolve()
            target = (base / relpath).resolve()
            if base not in target.parents or not target.is_file():
                return "Not found", 404
            return send_from_directory(str(target.parent), target.name)

        @self.app.route("/api/images")
        def images():
            """Recent downloaded images for the gallery."""
            crawler = self.crawler_getter()
            if crawler is None:
                return jsonify({"success": True, "items": []})
            limit = min(int(request.args.get("limit", 30)), 100)
            image_paths = crawler.evaluator.get_downloaded_images()
            # Files can vanish mid-run (deletion flushes / manual cleanup):
            # drop them before sorting by mtime, or the endpoint 500s
            image_paths = [p for p in image_paths if p.exists()]
            image_paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            items = [
                {
                    "filename": p.name,
                    "category": p.parent.name,
                    "url": f"/files/{p.parent.name}/{p.name}",
                }
                for p in image_paths[:limit]
            ]
            self._record_access(
                "images", len(items),
                f"Image gallery query: returned {len(items)} of {len(image_paths)} images",
            )
            return jsonify({"success": True, "items": items})

        @self.app.route("/api/reference", methods=["POST"])
        def add_reference():
            """Mark a downloaded image as an approved reference."""
            crawler = self.crawler_getter()
            if crawler is None:
                return jsonify({"success": False, "error": "not ready"}), 503

            data = request.get_json(silent=True) or {}
            filename = str(data.get("filename", "")).strip()
            image_path = crawler.find_downloaded_image(filename)
            if image_path is None:
                return jsonify({
                    "success": False,
                    "error": f"image not found: {filename}",
                }), 404

            entry = crawler.reference_pool.add_reference(
                str(image_path), category=image_path.parent.name,
            )
            if entry is None:
                return jsonify({
                    "success": False, "error": "failed to add reference",
                }), 500
            return jsonify({"success": True, "reference": entry})

        @self.app.route("/api/references")
        def references():
            crawler = self.crawler_getter()
            if crawler is None:
                return jsonify({"success": True, "items": []})
            ref_metas = crawler.reference_pool.list_references()
            items = [
                {
                    **meta,
                    "url": f"/files/.references/{meta['filename']}",
                }
                for meta in ref_metas
            ]
            self._record_access(
                "references", len(items),
                f"Reference pool query: returned {len(items)} reference images",
            )
            return jsonify({"success": True, "items": items})

        @self.app.route("/api/reference/remove", methods=["POST"])
        def remove_reference():
            crawler = self.crawler_getter()
            if crawler is None:
                return jsonify({"success": False, "error": "not ready"}), 503
            data = request.get_json(silent=True) or {}
            filename = str(data.get("filename", "")).strip()
            removed = crawler.reference_pool.remove_reference(filename)
            if not removed:
                return jsonify({
                    "success": False,
                    "error": f"reference not found: {filename}",
                }), 404
            return jsonify({"success": True})

        @self.app.route("/api/understanding/report")
        def understanding_report():
            """Requirement-understanding report review: return session state and the full report."""
            crawler = self.crawler_getter()
            session = getattr(crawler, "_understanding_review", None) \
                if crawler else None
            if not session:
                return jsonify({"pending": False, "content": ""})

            content = ""
            report_path = session.get("report_path") or ""
            if session.get("status") == "pending" and report_path:
                try:
                    content = Path(report_path).read_text(encoding="utf-8")
                except OSError as e:
                    logger.warning("[LiveConsole] Cannot read report: %s", e)
            if session.get("status") == "pending":
                logger.debug("[LiveConsole][understanding] Report queried (pending review)")
            return jsonify({
                "pending": session.get("status") == "pending",
                "report_path": report_path,
                "content": content,
            })

        @self.app.route("/api/understanding/review", methods=["POST"])
        def understanding_review():
            """Submit the requirement-understanding review result: accept (use edited content) / skip."""
            crawler = self.crawler_getter()
            if crawler is None:
                return jsonify({"success": False, "error": "not ready"}), 503
            data = request.get_json(silent=True) or {}
            action = str(data.get("action", "")).strip().lower()
            if action not in ("accept", "skip"):
                return jsonify({
                    "success": False, "error": "action must be accept or skip",
                }), 400
            content = str(data.get("content", ""))
            if action == "accept" and not content.strip():
                return jsonify({
                    "success": False, "error": "report content is empty",
                }), 400
            ok = crawler.submit_understanding_review(action, content)
            if not ok:
                return jsonify({
                    "success": False,
                    "error": "no pending review (already submitted or not started)",
                }), 409
            logger.info("[LiveConsole][understanding] Review result submitted: %s", action)
            return jsonify({"success": True})

    # ------------------------------------------------------------------ #
    #  Lifecycle                                                           #
    # ------------------------------------------------------------------ #

    def start(self) -> bool:
        """Start the console in a daemon thread. Idempotent."""
        if self._thread and self._thread.is_alive():
            return True

        def _run():
            try:
                self.app.run(
                    host="127.0.0.1", port=self.port,
                    debug=False, use_reloader=False, threaded=True,
                )
            except OSError as e:
                logger.error(
                    "[LiveConsole] Failed to bind port %d: %s",
                    self.port, e,
                )

        self._thread = threading.Thread(
            target=_run, daemon=True, name="LiveConsole",
        )
        self._thread.start()

        logger.info("=" * 60)
        logger.info("[LiveConsole] Resident console started")
        logger.info("  Open: http://127.0.0.1:%d", self.port)
        logger.info("  Type instructions anytime to adjust requirements,")
        logger.info("  keywords, categories or review criteria on the fly.")
        logger.info("=" * 60)
        return True


def create_live_console(channel, crawler_getter, port=None) -> LiveConsole:
    return LiveConsole(channel, crawler_getter, port)
