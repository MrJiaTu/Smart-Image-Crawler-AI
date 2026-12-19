"""
Web Image Reviewer
====================

Provides a Flask-based web interface for manual image quality review,
replacing interactive CLI prompts.
"""

import os
import webbrowser
import threading
import logging
from typing import List, Dict, Tuple
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    from flask import Flask, render_template, request, jsonify, send_from_directory
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False


TEMPLATE_DIR = Path(__file__).parent / "templates"


class WebReviewer:
    """Web-based image quality reviewer."""

    def __init__(self, evaluator, port: int = 5000):
        if not FLASK_AVAILABLE:
            raise ImportError("Flask not installed. Install with: pip install flask")

        self.evaluator = evaluator
        self.port = port
        self.app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
        self.images: List[Dict] = []
        self.review_complete = False
        self.deleted_count = 0
        self.errors: List[str] = []

        self._setup_routes()

    def _setup_routes(self):
        """Register Flask routes."""

        @self.app.route("/")
        def index():
            return render_template(
                "tem.html", images=self.images, total=len(self.images),
            )

        @self.app.route("/images/<filename>")
        def serve_image(filename):
            for img in self.images:
                if img["filename"] == filename:
                    directory = os.path.dirname(img["file_path"])
                    return send_from_directory(directory, filename)
            return "Not found", 404

        @self.app.route("/api/submit", methods=["POST"])
        def submit():
            data = request.get_json(silent=True)
            indices = data.get("to_delete") if isinstance(data, dict) else None
            if not isinstance(indices, list) or any(
                type(i) is not int or not 0 <= i < len(self.images) for i in indices
            ):
                return jsonify(success=False, error="Invalid selection"), 400
            if self.review_complete:
                return jsonify(success=False, error="Review already submitted"), 409
            selected = set(indices)
            decisions = {
                item["filename"]: index in selected
                for index, item in enumerate(self.images)
            }
            deleted, errors = self.evaluator._process_low_quality(
                delete=True, decisions=decisions,
            )

            self.deleted_count = deleted
            self.errors = errors
            self.review_complete = True

            return jsonify({
                "success": True,
                "deleted_count": deleted,
                "errors": errors,
            })

        @self.app.route("/api/status")
        def status():
            return jsonify({
                "complete": self.review_complete,
                "deleted_count": self.deleted_count,
                "errors": self.errors,
            })

    def review(self, images: List[Dict]) -> Tuple[int, List[str]]:
        """
        Launch the web review interface.

        Returns:
            (deleted_count, error_list)
        """
        self.images = images
        self.review_complete = False
        self.deleted_count = 0
        self.errors = []

        if not images:
            logger.info("No images to review.")
            return 0, []

        logger.info("=" * 60)
        logger.info("Launching web review (%d images)", len(images))
        logger.info("=" * 60)
        logger.info("Open in browser: http://localhost:%d", self.port)
        logger.info("Click 'Submit Review' when done")
        logger.info("=" * 60)

        # Bind before opening a browser. Werkzeug can raise SystemExit on
        # bind failure and must not take down the crawler with it.
        from werkzeug.serving import make_server
        try:
            httpd = make_server("127.0.0.1", self.port, self.app)
        except (OSError, SystemExit) as exc:
            return 0, [f"Cannot start review server on port {self.port}: {exc}"]

        with httpd as server:
            server.timeout = 0.5
            opener = threading.Timer(
                1.5, lambda: webbrowser.open(f"http://localhost:{self.port}")
            )
            opener.start()
            try:
                while not self.review_complete and not self.evaluator.should_stop():
                    server.handle_request()
            finally:
                opener.cancel()
        return self.deleted_count, self.errors


def review_images_web(
    evaluator, images: List[Dict], port: int = 5000,
) -> Tuple[int, List[str]]:
    """
    Review images via a web interface.

    Args:
        evaluator: ImageQualityEvaluator instance.
        images: List of image dicts for review.
        port: Web server port.

    Returns:
        (deleted_count, error_list)
    """
    reviewer = WebReviewer(evaluator, port)
    return reviewer.review(images)
