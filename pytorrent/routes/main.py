from __future__ import annotations

from pathlib import Path
import json
from urllib.parse import unquote, urlsplit

from flask import Blueprint, render_template, Response, request, redirect, url_for, abort, send_file
from ..services.preferences import get_preferences, list_profiles, active_profile, get_profile, BOOTSTRAP_THEMES, PYTORRENT_THEMES, PYTORRENT_BOOTSTRAP_THEME_PREFIX, normalize_pytorrent_theme, UI_FRAMEWORKS, FONT_FAMILIES
from ..services import auth, pdf_preview_links, rtorrent, prometheus_metrics
from . import _downloads as downloads
from ..config import SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL, METRICS_PATH
from ..services.frontend_assets import asset_path, bootstrap_css_path, static_hash
from flask import current_app, send_from_directory

bp = Blueprint("main", __name__)


def _asset_url(key: str) -> str:
    path = asset_path(key)
    return path if path.startswith("http") else url_for("static", filename=path)


def _bootstrap_json_value(value, fallback, expected_type):
    # Note: Stored JSON preferences are normalized before they reach JavaScript so one malformed legacy value cannot break the whole page bootstrap.
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return fallback
    return parsed if isinstance(parsed, expected_type) else fallback


def _bootstrap_static_url(filename: str) -> str:
    path = Path(current_app.static_folder or "") / filename
    try:
        path.stat()
        return url_for("static", filename=filename, v=static_hash(Path(current_app.static_folder or "")))
    except OSError:
        return url_for("static", filename=filename)


def _theme_asset_url(path: str) -> str:
    if path.startswith("http"):
        return path
    if path.startswith("/static/"):
        path = path[len("/static/"):]
    return _bootstrap_static_url(path)


def _bootstrap_theme_urls() -> dict[str, str]:
    # Note: Theme URLs are serialized inside the same bootstrap payload as the remaining frontend configuration.
    return {key: _theme_asset_url(bootstrap_css_path(key)) for key in BOOTSTRAP_THEMES.keys()}


def _pytorrent_theme_urls() -> dict[str, str]:
    # Native themes extend pytorrent.css. Compatible Bootstrap themes keep their
    # own CSS assets but can be selected while the PyTorrent JavaScript runtime is active.
    urls = {
        key: _bootstrap_static_url(f"libs/pytorrent-ui/themes/{key}.css")
        for key in PYTORRENT_THEMES.keys()
    }
    for key in BOOTSTRAP_THEMES.keys():
        urls[f"{PYTORRENT_BOOTSTRAP_THEME_PREFIX}{key}"] = _theme_asset_url(bootstrap_css_path(key))
    return urls


def _pytorrent_theme_effect_urls() -> dict[str, str]:
    # Note: Only native PyTorrent themes receive executable visual-effect modules; compatible Bootstrap skins intentionally have no module.
    return {
        key: _bootstrap_static_url(f"libs/pytorrent-ui/effects/themes/{key}.js")
        for key in PYTORRENT_THEMES.keys()
    }


def _frontend_bootstrap_config(prefs: dict, profile: dict | None, current_user: dict | None) -> dict:
    # Note: Build one typed Python payload and serialize it once in Jinja instead of concatenating executable JavaScript fragments.
    def flag(key: str, default: bool = False) -> int:
        value = prefs.get(key)
        if value is None:
            value = default
        return 1 if bool(value) else 0

    def number(key: str, default: int) -> int:
        try:
            value = prefs.get(key)
            return int(value) if value is not None else default
        except (TypeError, ValueError):
            return default

    toast_mode = str(prefs.get("toast_notification_mode") or "all").strip().lower()
    if toast_mode not in {"important", "all"}:
        toast_mode = "all"
    history_mode = str(prefs.get("notification_history_mode") or "important").strip().lower()
    if history_mode not in {"important", "all"}:
        history_mode = "important"

    return {
        "authEnabled": 1 if auth.enabled() else 0,
        "authProvider": auth.provider(),
        "externalAuth": 1 if auth.uses_external_provider() else 0,
        "currentUser": current_user,
        "canManageProfiles": 1 if (not auth.enabled() or auth.is_admin(current_user)) else 0,
        "activeProfile": profile.get("id") if profile else None,
        "activeProfileCanWrite": bool(auth.can_write_profile(int(profile.get("id") or 0))) if profile else None,
        "capabilities": auth.capabilities(int(profile.get("id") or 0) if profile else None),
        "tableColumns": _bootstrap_json_value(prefs.get("table_columns_json"), {}, dict),
        "torrentSort": _bootstrap_json_value(prefs.get("torrent_sort_json"), {}, dict),
        "activeFilter": str(prefs.get("active_filter") or "all"),
        "detailPanelHeight": number("detail_panel_height", 255),
        "peersRefreshSeconds": number("peers_refresh_seconds", 0),
        "portCheckEnabled": flag("port_check_enabled"),
        "freeSpaceCheckEnabled": flag("free_space_check_enabled", True),
        "interfaceScale": number("interface_scale", 80),
        "torrentListFontSize": number("torrent_list_font_size", 12),
        "compactTorrentListEnabled": flag("compact_torrent_list_enabled", True),
        "titleSpeedEnabled": flag("title_speed_enabled", True),
        "trackerFaviconsEnabled": flag("tracker_favicons_enabled", True),
        "reverseDnsEnabled": flag("reverse_dns_enabled", True),
        "automationToastsEnabled": flag("automation_toasts_enabled", True),
        "smartQueueToastsEnabled": flag("smart_queue_toasts_enabled", True),
        "toastNotificationMode": toast_mode,
        "notificationHistoryEnabled": flag("notification_history_enabled"),
        "notificationHistoryMode": history_mode,
        "userUiState": _bootstrap_json_value(prefs.get("user_ui_state_json"), {}, dict),
        "profileUiState": _bootstrap_json_value(prefs.get("profile_ui_state_json"), {}, dict),
        "diskMonitorPaths": _bootstrap_json_value(prefs.get("disk_monitor_paths_json"), [], list),
        "storageRoots": _bootstrap_json_value(prefs.get("storage_roots_json"), [], list),
        "diskMonitorMode": str(prefs.get("disk_monitor_mode") or "default"),
        "diskMonitorSelectedPath": str(prefs.get("disk_monitor_selected_path") or ""),
        "diskMonitorUpdatedByLabel": str(prefs.get("disk_monitor_updated_by_label") or prefs.get("disk_monitor_owner_label") or ""),
        "bootstrapTheme": str(prefs.get("bootstrap_theme") or "default"),
        "pytorrentTheme": str(prefs.get("pytorrent_theme") or "default"),
        "pytorrentAnimationsEnabled": flag("pytorrent_animations_enabled", True),
        "pytorrentThemeEffectsEnabled": flag("pytorrent_theme_effects_enabled"),
        "pytorrentImmersiveEffectsEnabled": flag("pytorrent_immersive_effects_enabled"),
        "themeStatusAccentsEnabled": flag("theme_status_accents_enabled"),
        "uiFramework": str(prefs.get("ui_framework") or "pytorrent"),
        "fontFamily": str(prefs.get("font_family") or "default"),
        "footerItems": _bootstrap_json_value(prefs.get("footer_items_json"), {}, dict),
        "footerOrder": _bootstrap_json_value(prefs.get("footer_order_json"), [], list),
        "footerSeparatorsEnabled": flag("footer_separators_enabled", True),
        "easterEggEnabled": flag("easter_egg_enabled"),
        "easterEggLoadingImageUrl": str(prefs.get("easter_egg_loading_image_url") or ""),
        "easterEggClickImageUrl": str(prefs.get("easter_egg_click_image_url") or ""),
        "bootstrapThemes": BOOTSTRAP_THEMES,
        "pytorrentThemes": PYTORRENT_THEMES,
        "bootstrapThemeUrls": _bootstrap_theme_urls(),
        "pytorrentThemeUrls": _pytorrent_theme_urls(),
        "pytorrentThemeEffectUrls": _pytorrent_theme_effect_urls(),
        "pytorrentFrameworkCssUrl": _bootstrap_static_url("pytorrent.css"),
        "fontFamilies": FONT_FAMILIES,
        "staticHash": static_hash(Path(current_app.static_folder or "")),
        "smartQueueTechnicalLabel": SMART_QUEUE_LABEL,
        "smartQueueStalledLabel": SMART_QUEUE_STALLED_LABEL,
        "sidebarLabelsExpanded": flag("sidebar_labels_expanded"),
        "sidebarShortcutsExpanded": flag("sidebar_shortcuts_expanded"),
        "systemUsageChartMode": str(prefs.get("system_usage_chart_mode") or "combined"),
        "systemUsageChartExpanded": flag("system_usage_chart_expanded"),
    }


def _profile_for_temporary_target(target: dict):
    profile_id = int(target.get("profile_id") or 0)
    owner_user_id = int(target.get("user_id") or 0)
    if auth.enabled() and owner_user_id != auth.current_user_id():
        abort(403)
    if not auth.can_access_profile(profile_id):
        abort(403)
    profile = active_profile() if not profile_id else get_profile(profile_id)
    if not profile:
        abort(404)
    return profile


@bp.get(METRICS_PATH)
def metrics():
    # Note: Prometheus scrapes cached/in-memory runtime data only; this endpoint never triggers rTorrent work.
    return prometheus_metrics.response()


@bp.get("/favicon.ico")
def favicon_ico():
    response = send_from_directory(
        current_app.static_folder,
        "favicon.svg",
        mimetype="image/svg+xml",
    )
    return response


def _safe_login_next(value: str | None) -> str:
    """Accept only same-site relative login destinations."""
    # Note: Reject absolute, protocol-relative and encoded backslash/control variants so browsers cannot normalize ?next= into an external redirect.
    target = str(value or "").strip()
    decoded = unquote(target)
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(char) < 32 for char in decoded)
    ):
        return url_for("main.index")
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        return url_for("main.index")
    return target


@bp.route("/login", methods=["GET", "POST"])
def login():
    # Note: When optional authentication is disabled, /login is intentionally unavailable.
    if not auth.enabled():
        abort(404)
    next_url = _safe_login_next(request.args.get("next"))
    if auth.uses_external_provider():
        user = auth.authenticate_external_user()
        if user:
            return redirect(next_url)
        return render_template(
            "login.html",
            error="External authentication headers were not accepted by pyTorrent.",
            external_provider=auth.provider(),
        ), 401
    error = ""
    if request.method == "POST":
        try:
            user = auth.login_user(request.form.get("username", ""), request.form.get("password", ""))
            error = "Invalid username or password"
        except auth.LoginThrottled as exc:
            user, error = None, str(exc)
        if user:
            return redirect(next_url)
    return render_template("login.html", error=error, external_provider=None)


@bp.get("/logout")
def logout():
    # Note: External providers such as Tinyauth own the login session, so pyTorrent must not pretend to log the user out locally.
    if auth.uses_external_provider():
        return redirect(url_for("main.index"))
    auth.logout_user()
    if not auth.enabled():
        return redirect(url_for("main.index"))
    return redirect(url_for("main.login"))


@bp.get("/")
def index():
    prefs = get_preferences()
    profile = active_profile()
    current_user = auth.current_user()
    bootstrap_config = _frontend_bootstrap_config(prefs, profile, current_user)
    pytorrent_theme_urls = _pytorrent_theme_urls()
    active_pytorrent_theme = normalize_pytorrent_theme(prefs.get("pytorrent_theme"), "default")
    if active_pytorrent_theme not in pytorrent_theme_urls:
        active_pytorrent_theme = "default"
    return render_template(
        "index.html",
        prefs=prefs,
        profiles=list_profiles(),
        active_profile=profile,
        bootstrap_themes=BOOTSTRAP_THEMES,
        pytorrent_themes=PYTORRENT_THEMES,
        normalized_pytorrent_theme=active_pytorrent_theme,
        pytorrent_theme_url=pytorrent_theme_urls[active_pytorrent_theme],
        ui_frameworks=UI_FRAMEWORKS,
        font_families=FONT_FAMILIES,
        auth_enabled=auth.enabled(),
        auth_provider=auth.provider(),
        external_auth=auth.uses_external_provider(),
        current_user=current_user,
        smart_queue_label=SMART_QUEUE_LABEL,
        smart_queue_stalled_label=SMART_QUEUE_STALLED_LABEL,
        bootstrap_config=bootstrap_config,
    )




@bp.get("/preview/pdf/<token>")
def pdf_preview(token: str):
    # Note: This route keeps browser-visible PDF links inside the app and delegates streaming to the existing rTorrent file reader.
    target = pdf_preview_links.get_pdf_preview_link(token)
    if not target:
        abort(404)
    profile = _profile_for_temporary_target(target)
    item = rtorrent.torrent_download_file_info(profile, target["torrent_hash"], int(target["file_index"]))
    if Path(item.get("download_name") or "").suffix.lower() != ".pdf":
        abort(404)
    return downloads.send_torrent_data_file(profile, item, inline_pdf=True)


@bp.get("/download/<token>")
def temporary_download(token: str):
    # Note: UI download actions resolve API-created temporary tokens here, keeping browser-visible URLs outside /api/.
    target = pdf_preview_links.get_temporary_link(token)
    if not target:
        abort(404)
    profile = _profile_for_temporary_target(target)
    kind = str(target.get("kind") or "")
    if kind == "file_download":
        return downloads.send_torrent_data_file(profile, rtorrent.torrent_download_file_info(profile, target["torrent_hash"], int(target["file_index"])))
    if kind == "file_zip_download":
        items = rtorrent.torrent_download_zip_items(profile, target["torrent_hash"], target.get("indexes"))
        return downloads.send_torrent_data_zip(profile, target["torrent_hash"], items)
    if kind == "torrent_file_download":
        return downloads.send_exported_torrent(profile, target["torrent_hash"])
    if kind == "torrent_files_zip_download" and target.get("hashes"):
        return downloads.send_exported_torrents_zip(profile, target["hashes"])
    abort(404)


@bp.get("/docs")
def docs():
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>pyTorrent API Docs</title><link rel="stylesheet" href="{_asset_url('swagger_css')}"></head><body><div id="swagger-ui"></div><script src="{_asset_url('swagger_js')}"></script><script>window.onload=()=>SwaggerUIBundle({{url:'/api/openapi.json',dom_id:'#swagger-ui',deepLinking:true,persistAuthorization:true}});</script></body></html>"""
    return Response(html, mimetype="text/html")


@bp.get("/api/openapi.json")
def openapi():
    spec_path = Path(current_app.root_path) / "openapi" / "openapi.json"
    response = send_file(spec_path, mimetype="application/json", conditional=False, max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, private"
    return response
