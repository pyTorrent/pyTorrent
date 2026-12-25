from __future__ import annotations

import gzip
from pathlib import Path
import sqlite3
from xmlrpc.client import Fault

from flask import Flask, jsonify, render_template, request, url_for
from flask_socketio import SocketIO
from werkzeug.middleware.proxy_fix import ProxyFix
from .config import (
    SECRET_KEY,
    SESSION_COOKIE_SECURE,
    PROXY_FIX_ENABLE,
    PROXY_FIX_X_FOR,
    PROXY_FIX_X_PROTO,
    PROXY_FIX_X_HOST,
    PROXY_FIX_X_PORT,
    PROXY_FIX_X_PREFIX,
    SOCKETIO_CORS_ALLOWED_ORIGINS,
    STATIC_CACHE_MAX_AGE,
    STATIC_CACHE_IMMUTABLE,
    MAX_UPLOAD_MB,
    FRAME_ANCESTORS,
)
from .db import init_db
from .services.frontend_assets import asset_path, bootstrap_css_path, initialize_static_hash, static_hash, validate_offline_assets

socketio = SocketIO(cors_allowed_origins=SOCKETIO_CORS_ALLOWED_ORIGINS, ping_timeout=30, async_mode="threading")

COMPRESS_JSON_FROM_BYTES = 64 * 1024


def _wants_json_response() -> bool:
    """Return true for API/error clients that should not receive an HTML page."""
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return request.path.startswith("/api/") or best == "application/json"


def register_error_pages(app: Flask) -> None:
    @app.errorhandler(404)
    def not_found(error):
        if _wants_json_response():
            return jsonify({"ok": False, "error": "Not found"}), 404
        return render_template(
            "error.html",
            code=404,
            title="Page not found",
            message="The requested pyTorrent view does not exist or is not available.",
            icon="fa-compass-drafting",
        ), 404

    @app.errorhandler(403)
    def forbidden_http(error):
        message = str(getattr(error, "description", "") or "Forbidden").strip() or "Forbidden"
        if _wants_json_response():
            return jsonify({"ok": False, "error": message}), 403
        return render_template(
            "error.html",
            code=403,
            title="Forbidden",
            message=message,
            icon="fa-lock",
        ), 403

    from .services import rtorrent

    @app.errorhandler(rtorrent.RtorrentUnavailableError)
    def rtorrent_unavailable(error):
        message = rtorrent.rtorrent_error_message(error)
        if _wants_json_response():
            return jsonify({"ok": False, "error": message, "code": "rtorrent_unavailable"}), 503
        return render_template("error.html", code=503, title="rTorrent unavailable", message=message, icon="fa-plug-circle-xmark"), 503

    @app.errorhandler(Fault)
    @app.errorhandler(rtorrent.MissingTorrentError)
    def rtorrent_rejected(error):
        missing = rtorrent.is_missing_torrent_error(error)
        message = "The torrent is no longer loaded in rTorrent" if missing else f"rTorrent rejected the request: {getattr(error, 'faultString', error)}"
        status = 404 if missing else 502
        if _wants_json_response():
            return jsonify({"ok": False, "error": message}), status
        return render_template("error.html", code=status, title="rTorrent", message=message, icon="fa-triangle-exclamation"), status

    @app.errorhandler(ValueError)
    def bad_request_value(error):
        message = str(error).strip() or "Invalid request"
        if _wants_json_response():
            return jsonify({"ok": False, "error": message}), 400
        return render_template(
            "error.html",
            code=400,
            title="Invalid request",
            message=message,
            icon="fa-triangle-exclamation",
        ), 400

    @app.errorhandler(PermissionError)
    def forbidden_operation(error):
        message = str(error).strip() or "Forbidden"
        if _wants_json_response():
            lowered = message.lower()
            code = "permission_denied"
            if lowered in {"read-only profile access", "no write access to profile"}:
                code = "profile_read_only"
            elif lowered in {"admin only", "administrator permission is required"}:
                code = "admin_required"
            return jsonify({"ok": False, "error": message, "code": code}), 403
        return render_template(
            "error.html",
            code=403,
            title="Forbidden",
            message=message,
            icon="fa-lock",
        ), 403

    @app.errorhandler(sqlite3.IntegrityError)
    def database_integrity_error(error):
        # Note: Constraint failures on destructive API operations are conflicts, not application crashes.
        if _wants_json_response():
            return jsonify({"ok": False, "error": "Database constraint conflict; no partial delete was committed."}), 409
        return render_template(
            "error.html",
            code=409,
            title="Database conflict",
            message="The requested change conflicts with dependent data and was not committed.",
            icon="fa-link-slash",
        ), 409

    @app.errorhandler(sqlite3.OperationalError)
    def database_operational_error(error):
        # Note: Locked/unavailable SQLite errors should produce a recoverable API response instead of a raw 500 page.
        if _wants_json_response():
            return jsonify({"ok": False, "error": "Database is temporarily unavailable. Please retry the operation."}), 503
        return render_template(
            "error.html",
            code=503,
            title="Database unavailable",
            message="The database could not complete the operation. Please retry.",
            icon="fa-database",
        ), 503

    @app.errorhandler(400)
    @app.errorhandler(405)
    @app.errorhandler(415)
    def request_refused(error):
        if _wants_json_response():
            return jsonify({"ok": False, "error": str(error.description)}), error.code
        return error

    @app.errorhandler(413)
    def upload_too_large(error):
        message = f"The upload is larger than {MAX_UPLOAD_MB} MB. The limit is set by PYTORRENT_MAX_UPLOAD_MB."
        if _wants_json_response():
            return jsonify({"ok": False, "error": message}), 413
        return render_template("error.html", code=413, title="Upload too large", message=message, icon="fa-triangle-exclamation"), 413

    @app.errorhandler(500)
    def server_error(error):
        if _wants_json_response():
            return jsonify({"ok": False, "error": "Internal server error"}), 500
        return render_template(
            "error.html",
            code=500,
            title="Application error",
            message="pyTorrent hit an internal error while handling this request.",
            icon="fa-bug",
        ), 500


def create_app() -> Flask:
    validate_offline_assets()
    app = Flask(__name__)
    initialize_static_hash(Path(app.static_folder or ""))
    from .logging_config import configure_logging
    configure_logging(app)
    if PROXY_FIX_ENABLE:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=PROXY_FIX_X_FOR,
            x_proto=PROXY_FIX_X_PROTO,
            x_host=PROXY_FIX_X_HOST,
            x_port=PROXY_FIX_X_PORT,
            x_prefix=PROXY_FIX_X_PREFIX,
        )
    app.secret_key = SECRET_KEY
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=SESSION_COOKIE_SECURE,
        MAX_CONTENT_LENGTH=MAX_UPLOAD_MB * 1024 * 1024,
    )

    @app.context_processor
    def static_helpers():
        def current_static_hash() -> str:
            return static_hash(Path(app.static_folder or ""))

        def static_url(filename: str) -> str:
            path = Path(app.static_folder or "") / filename
            try:
                path.stat()
                # Note: A single JS/CSS hash keeps module imports, stylesheets and local libraries on the same cache version.
                return url_for("static", filename=filename, v=current_static_hash())
            except OSError:
                return url_for("static", filename=filename)

        def frontend_asset_url(key: str) -> str:
            path = asset_path(key)
            return path if path.startswith("http") else static_url(path)

        def bootstrap_theme_url(theme: str | None = None) -> str:
            path = bootstrap_css_path(theme)
            return path if path.startswith("http") else static_url(path)

        return {
            "static_url": static_url,
            "frontend_asset_url": frontend_asset_url,
            "bootstrap_theme_url": bootstrap_theme_url,
            "static_hash": current_static_hash,
        }

    @app.after_request
    def compress_large_json(response):
        """Compress long lists: 30 000 torrents are 22 MB as text and 2 MB compressed, which takes about 30 ms."""
        if (
            response.mimetype == "application/json" and response.status_code == 200 and not response.is_streamed
            and "Content-Encoding" not in response.headers and (response.content_length or 0) >= COMPRESS_JSON_FROM_BYTES
        ):
            response.vary.add("Accept-Encoding")
            if request.accept_encodings["gzip"]:
                response.set_data(gzip.compress(response.get_data(), 3))
                response.headers["Content-Encoding"] = "gzip"
        return response

    @app.after_request
    def cache_headers(response):
        static_file = request.path.startswith("/static/")
        tracker_icon = request.path.startswith("/static/tracker_favicons/")
        favicon = request.path in ("/favicon.ico", "/favicon.svg")
        openapi_spec = request.path == "/api/openapi.json"

        if (static_file and not tracker_icon) or favicon:
            if STATIC_CACHE_MAX_AGE > 0:
                cache_control = f"public, max-age={STATIC_CACHE_MAX_AGE}"
                if STATIC_CACHE_IMMUTABLE:
                    cache_control += ", immutable"
                response.headers["Cache-Control"] = cache_control
            else:
                response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        elif openapi_spec:
            response.headers["Cache-Control"] = "private, no-cache, must-revalidate"
        else:
            response.headers["Cache-Control"] = "private, no-store"

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        # Same-origin keeps the Referer that the API uses as a fallback when a browser sends no Origin.
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/static/tracker_favicons/"):
            # These files come from foreign sites; an SVG among them could carry a script.
            response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        elif FRAME_ANCESTORS != "*":
            response.headers.setdefault("Content-Security-Policy", f"frame-ancestors {FRAME_ANCESTORS}")
        return response

    from .routes.main import bp as main_bp
    from .routes.api import bp as api_bp
    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp)
    from .routes.qbittorrent import bp as qbittorrent_bp
    app.register_blueprint(qbittorrent_bp)
    register_error_pages(app)
    init_db()
    from .services.speed_peaks import load_cache
    load_cache()
    from .services.auth import install_guards
    install_guards(app)

    @app.before_request
    def require_json_object():
        if request.path.startswith("/api/") and request.is_json:
            data = request.get_json(silent=True)
            if data is not None and not isinstance(data, dict):
                return jsonify({"ok": False, "error": "The request body must be a JSON object"}), 400
        return None

    socketio.init_app(app)
    from .services.workers import set_socketio, start_watchdog
    from .services.operation_logs import set_socketio as set_operation_logs_socketio
    set_socketio(socketio)
    # Note: Operation logs reuse the same Socket.IO instance and profile rooms as the rest of the live UI.
    set_operation_logs_socketio(socketio)
    start_watchdog()
    from .services.websocket import register_socketio_handlers
    register_socketio_handlers(socketio)
    from .services.connection_diagnostics import register_socketio_handlers as register_connection_diagnostics_handlers
    register_connection_diagnostics_handlers(socketio)
    from .services.startup_config import schedule_startup_config_apply
    schedule_startup_config_apply(socketio)
    from .services import rtorrent_activity
    rtorrent_activity.start(socketio)
    from .services.background_automations import start_scheduler as start_background_automation_scheduler
    start_background_automation_scheduler(socketio)
    from .services.rss import start_scheduler as start_rss_scheduler
    from .services.ratio_rules import start_scheduler as start_ratio_scheduler
    from .services.download_planner import start_scheduler as start_download_planner_scheduler
    from .services.backup import start_scheduler as start_backup_scheduler
    start_rss_scheduler(socketio)
    start_ratio_scheduler(socketio)
    from .services.qbittorrent import start_scheduler as start_share_limit_scheduler
    start_share_limit_scheduler(socketio)
    start_download_planner_scheduler(socketio)
    start_backup_scheduler()
    from .services.background_cache_warmup import start_scheduler as start_cache_warmup_scheduler
    start_cache_warmup_scheduler(socketio)
    return app
