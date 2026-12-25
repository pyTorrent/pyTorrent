from __future__ import annotations
from ._shared import *
import bisect
import logging
import posixpath

from flask import g

from ..services import operation_logs, connection_diagnostics, rtorrent_activity, user_paths
from ..services.frontend_assets import static_hash
from ..utils import process_cpu_percent

logger = logging.getLogger(__name__)

@bp.get("/system/disk")
def system_disk():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"})
    profile_id = int(profile["id"])
    try:
        # Note: Profile-switch reads are cache-only so a slow SCGI/df response can never block footer rendering.
        if str(request.args.get("cache_only") or "").lower() in {"1", "true", "yes", "on"}:
            cached = profile_status_cache.get_status(profile_id) or {}
            disk = cached.get("disk") if isinstance(cached.get("disk"), dict) else None
            poller_control.request_immediate_poll(profile_id)
            return ok({"disk": disk or {}, "profile_id": profile_id, "cached": True, "cache_ready": disk is not None})
        disk = _user_disk_status(profile)
        profile_status_cache.store_disk(profile_id, disk)
        return ok({"disk": disk, "profile_id": profile_id, "cached": False, "cache_ready": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)})



@bp.get("/system/status")
def system_status():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"})
    profile_id = int(profile["id"])
    try:
        # Note: Cache-only status is the fast profile-switch path and never performs a live rTorrent call.
        if str(request.args.get("cache_only") or "").lower() in {"1", "true", "yes", "on"}:
            cached = profile_status_cache.get_status(profile_id)
            poller_control.request_immediate_poll(profile_id)
            return ok({
                "status": cached or {"profile_id": profile_id},
                "profile_id": profile_id,
                "cached": True,
                "cache_ready": cached is not None,
            })
        health = rtorrent.endpoint_health(profile["scgi_url"])
        if health["consecutive_failures"] and torrent_cache.error(profile_id):
            # The poller already waits for this rTorrent; a request of a browser must not wait as well.
            return jsonify({"ok": False, "error": health["last_error"], "code": "rtorrent_unavailable"})
        torrent_cache.refresh_if_stale(profile, 5)
        if torrent_cache.error(profile_id):
            return jsonify({"ok": False, "error": torrent_cache.error(profile_id), "code": "rtorrent_unavailable"})
        status = rtorrent.system_status(profile, torrent_cache.snapshot(profile_id), include_disk=False)
        status["disk"] = _user_disk_status(profile)
        if bool(profile.get("is_remote")):
            try:
                usage = rtorrent.remote_system_usage(profile)
                status.update(usage)
                status["usage_available"] = usage.get("cpu") is not None or usage.get("ram") is not None
            except Exception as exc:
                # Note: A transiently slow remote host keeps the last valid CPU/RAM/load sample instead of replacing the graph with a false zero.
                previous = profile_status_cache.get_status(profile_id) or {}
                for key in ("cpu", "ram", "load_avg"):
                    if previous.get(key) is not None:
                        status[key] = previous.get(key)
                status["cpu_stale"] = status.get("cpu") is not None
                status["usage_source"] = "rtorrent-remote"
                status["usage_available"] = status.get("cpu") is not None or status.get("ram") is not None
                status["usage_error"] = str(exc)
        else:
            # Note: Local CPU/RAM/load use the same process-wide sampler as the poller so request-thread first samples cannot inject a false 0% CPU reading.
            usage = rtorrent.local_system_usage()
            status.update(usage)
            status["usage_available"] = usage.get("cpu") is not None or usage.get("ram") is not None
        status["profile_id"] = profile_id
        status["speed_peaks"] = speed_peaks.record(profile["id"], status.get("down_rate", 0), status.get("up_rate", 0))
        status = profile_status_cache.store_status(profile_id, status) or status
        return ok({"status": status, "profile_id": profile_id, "cached": False, "cache_ready": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)})



@bp.get("/static_hash")
def static_hash_get():
    # Note: This returns the startup-computed JS/CSS version without scanning files per request.
    value = static_hash()
    return ok({"static_hash": value, "version": value})


@bp.get("/health")
def health_check():
    # Note: Lightweight health endpoint avoids rTorrent calls, making it safe for frequent monitoring.
    try:
        with connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return ok({"status": "ok"})
    except Exception:
        # Note: Public health responses never expose database or filesystem exception details.
        logger.exception("Health check failed")
        return jsonify({"ok": False, "status": "error", "error": "Service health check failed"}), 500


@bp.get("/connection/diagnostics")
def connection_diagnostics_get():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    # Note: Passive diagnostics read only state already produced by the existing poller.
    return ok({"diagnostics": connection_diagnostics.passive_snapshot(profile)})


@bp.get("/connection/activity")
def connection_activity_get():
    """Tell what rTorrent is doing while it does not answer; never asks rTorrent itself."""
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    return ok({"activity": rtorrent_activity.current(int(profile["id"]))})


@bp.post("/connection/diagnostics/probe")
def connection_diagnostics_probe():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    # Note: Active SCGI diagnostics run only after an explicit user click in the connection popover.
    return ok({
        "probe": connection_diagnostics.run_active_scgi_probe(profile),
        "diagnostics": connection_diagnostics.passive_snapshot(profile),
    })


@bp.get("/health/nagios")
def health_check_nagios():
    # Note: Plain-text response is compatible with simple Nagios check_http probes.
    try:
        with connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return "OK - pyTorrent API healthy\n", 200, {"Content-Type": "text/plain; charset=utf-8"}
    except Exception:
        # Note: Monitoring receives a stable generic failure while technical details remain in server logs.
        logger.exception("Nagios health check failed")
        return "CRITICAL - pyTorrent API unhealthy\n", 500, {"Content-Type": "text/plain; charset=utf-8"}


@bp.get("/app/status")
def app_status():
    started = time.perf_counter()
    profile = request_profile()
    proc = psutil.Process(os.getpid())
    try:
        jobs = list_jobs(10, 0)
        jobs_total = jobs.get("total", 0)
    except Exception:
        jobs_total = 0
    include_cleanup = str(request.args.get("cleanup") or "").lower() in {"1", "true", "yes", "on"}
    status = {
        "pytorrent": {
            "ok": True,
            "pid": os.getpid(),
            "uptime_seconds": round(time.time() - proc.create_time(), 1),
            "memory_rss": proc.memory_info().rss,
            "memory_rss_h": rtorrent.human_size(proc.memory_info().rss),
            "threads": proc.num_threads(),
            "cpu_percent": process_cpu_percent(),
            "jobs_total": jobs_total,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "executable": sys.executable,
            "worker_threads": WORKERS,
            "open_files": _safe_len(proc.open_files) if hasattr(proc, "open_files") else None,
            "connections": _safe_len(lambda: proc.net_connections(kind="inet")) if hasattr(proc, "net_connections") else None,
        },
        "profile": auth.public_profile(profile),
        "scgi": None,
    }
    if not is_admin():
        for key in ("pid", "platform", "executable"):
            status["pytorrent"].pop(key)
    if include_cleanup:
        status["cleanup"] = cleanup_summary()
    if profile:
        try:
            status["scgi"] = rtorrent.scgi_diagnostics(profile)
        except Exception as exc:
            status["scgi"] = {"ok": False, "error": str(exc), "url": profile.get("scgi_url")}
        if not is_admin():
            for key in ("url", "host", "port", "path"):
                status["scgi"].pop(key, None)
        try:
            # Note: The diagnostics panel shows the same DL/UL records as the footer.
            status["speed_peaks"] = speed_peaks.current(profile["id"])
        except Exception as exc:
            status["speed_peaks"] = {"error": str(exc)}
        try:
            # Note: App status carries poller settings and runtime so the panel still renders when the separate poller endpoint is unavailable.
            poller_settings = poller_control.get_settings(int(profile["id"]))
            status["poller"] = {"settings": poller_settings, "runtime": poller_control.snapshot(int(profile["id"]), poller_settings)}
        except Exception as exc:
            status["poller"] = {"settings": {}, "runtime": {}, "error": str(exc)}
    try:
        # Note: App diagnostics keep preferences and port checks bound to the same explicit request profile.
        prefs = preferences.get_preferences(profile_id=int(profile["id"])) if profile else preferences.get_preferences()
        status["port_check"] = {"status": "disabled", "enabled": False} if not bool((prefs or {}).get("port_check_enabled")) else port_check_status(profile=profile, force=False)
    except Exception as exc:
        status["port_check"] = {"status": "error", "error": str(exc)}
    try:
        from ..services import background_cache_warmup
        status["background_cache_warmup"] = background_cache_warmup.status()
    except Exception as exc:
        status["background_cache_warmup"] = {"started": False, "error": str(exc)}
    status["api_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return ok({"status": status})



@bp.get("/port-check")
def port_check_get():
    # Note: Port-check reads are explicitly profile-bound; cache-only mode never touches rTorrent or the external checker.
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"})
    profile_id = int(profile["id"])
    user_id = default_user_id()
    if str(request.args.get("cache_only") or "").lower() in {"1", "true", "yes", "on"}:
        cached = cached_port_check_status(profile=profile, user_id=user_id)
        return ok({
            "port_check": cached,
            "profile_id": profile_id,
            "cached": True,
            "cache_ready": bool(cached.get("cache_ready")),
        })
    prefs = preferences.get_preferences(user_id, profile_id)
    if not bool((prefs or {}).get("port_check_enabled")):
        return ok({"port_check": {"status": "disabled", "enabled": False, "profile_id": profile_id}, "profile_id": profile_id})
    result = port_check_status(profile=profile, force=False, user_id=user_id)
    return ok({"port_check": result, "profile_id": profile_id, "cached": bool(result.get("cached"))})



@bp.post("/port-check")
def port_check_post():
    # Note: Manual checks keep their existing force behavior but are pinned to the requested profile for the entire request.
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"})
    profile_id = int(profile["id"])
    result = port_check_status(profile=profile, force=True, user_id=default_user_id())
    return ok({"port_check": result, "profile_id": profile_id, "cached": False})



@bp.get("/jobs")
def jobs_list():
    limit = int(request.args.get("limit", 50))
    offset = int(request.args.get("offset", 0))
    scope = str(request.args.get("scope") or "profile").lower()
    profile_id = None
    if scope != "global":
        profile = request_profile()
        if not profile:
            return jsonify({"ok": False, "error": "No profile"}), 400
        profile_id = int(profile["id"])
    elif not is_admin():
        raise PermissionError("Administrator permission is required")
    # Note: The UI reads profile-scoped jobs by default; scope=global remains an explicit admin diagnostics view.
    data = list_jobs(limit, offset, profile_id=profile_id)
    return ok({"jobs": data["rows"], "total": data["total"], "running_total": data["running_total"], "unfinished_total": data["unfinished_total"], "limit": data["limit"], "offset": data["offset"], "profile_id": profile_id, "scope": scope if scope == "global" else "profile"})



@bp.post("/jobs/clear")
def jobs_clear():
    scope = str(request.args.get("scope") or "profile").lower()
    profile_id = None
    if scope != "global":
        profile = request_profile(require_write=True)
        if not profile:
            return jsonify({"ok": False, "error": "No profile"}), 400
        profile_id = int(profile["id"])
    elif not is_admin():
        raise PermissionError("Administrator permission is required")
    if str(request.args.get("force") or "").lower() in {"1", "true", "yes"}:
        # Note: Emergency cleanup can still be global, but only when an admin explicitly requests scope=global.
        deleted = emergency_clear_jobs(profile_id=profile_id, actor_user_id=auth.current_user_id())
        return ok({"deleted": deleted, "emergency": True, "profile_id": profile_id, "scope": scope if scope == "global" else "profile"})
    deleted = clear_jobs(profile_id=profile_id)
    return ok({"deleted": deleted, "emergency": False, "profile_id": profile_id, "scope": scope if scope == "global" else "profile"})



@bp.get("/cleanup/summary")
def cleanup_status():
    return ok({"cleanup": cleanup_summary()})



@bp.post("/cleanup/cache")
def cleanup_profile_cache():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    profile_id = int(profile["id"])
    deleted: dict[str, int | dict] = {}
    # Note: Profile cache cleanup removes derived cache only. Torrents, preferences, rules and history stay intact.
    deleted["torrent_cache_rows"] = torrent_cache.clear_profile(profile_id)
    try:
        from ..services.torrent_summary import invalidate_summary
        invalidate_summary(profile_id)
        deleted["torrent_summary"] = 1
    except Exception:
        deleted["torrent_summary"] = 0
    try:
        runtime = rtorrent.clear_profile_runtime_caches(profile_id)
    except Exception as exc:
        runtime = {"error": str(exc)}
    deleted["runtime"] = runtime
    deleted["profile_status_cache"] = profile_status_cache.clear_profile(profile_id)
    with connect() as conn:
        exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='torrent_stats_cache'").fetchone()
        deleted["torrent_stats_cache"] = int((conn.execute("DELETE FROM torrent_stats_cache WHERE profile_id=?", (profile_id,)).rowcount if exists else 0) or 0)
        exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='tracker_summary_cache'").fetchone()
        deleted["tracker_summary_cache"] = int((conn.execute("DELETE FROM tracker_summary_cache WHERE profile_id=?", (profile_id,)).rowcount if exists else 0) or 0)
        conn.execute("DELETE FROM app_settings WHERE key LIKE ?", (f"port_check:{profile_id}:%",))
    return ok({"deleted": deleted, "cleanup": cleanup_summary()})


@bp.post("/cleanup/jobs")
def cleanup_jobs():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    # Note: Cleanup from the UI removes only finished jobs for the active profile.
    deleted = clear_jobs(profile_id=int(profile["id"]))
    return ok({"deleted": deleted, "profile_id": int(profile["id"]), "cleanup": cleanup_summary()})


@bp.post("/cleanup/database/vacuum")
def cleanup_database_vacuum():
    require_admin()
    data = request.get_json(silent=True) or {}
    try:
        result = database_maintenance.vacuum_database(force=bool(data.get("force")))
        return ok({"vacuum": result, "cleanup": cleanup_summary()})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "cleanup": cleanup_summary()}), 400



@bp.post("/cleanup/smart-queue")
def cleanup_smart_queue():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    profile_id = int(profile["id"])
    with connect() as conn:
        exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='smart_queue_history'").fetchone()
        if not exists:
            deleted = 0
        else:
            # Note: Cleanup is limited to the active profile so read/write permissions never affect other profiles.
            cur = conn.execute("DELETE FROM smart_queue_history WHERE profile_id=?", (profile_id,))
            deleted = int(cur.rowcount or 0)
    return ok({"deleted": deleted, "cleanup": cleanup_summary()})



@bp.post("/cleanup/operation-logs")
def cleanup_operation_logs():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    # Note: Operation log cleanup removes only profile-scoped log entries; torrents, jobs and settings stay intact.
    deleted = operation_logs.clear(int(profile["id"]))
    return ok({"deleted": deleted, "cleanup": cleanup_summary()})



@bp.post("/cleanup/planner")
def cleanup_planner():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    # Note: Planner cleanup removes only the active profile action history, not saved Planner settings.
    deleted = download_planner.clear_history(int(profile["id"]))
    return ok({"deleted": deleted, "cleanup": cleanup_summary()})


@bp.post("/cleanup/automations")
def cleanup_automations():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    profile_id = int(profile["id"])
    with connect() as conn:
        exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='automation_history'").fetchone()
        if not exists:
            deleted = 0
        else:
            # Note: Automation history is profile-scoped and can include rules owned by multiple users.
            cur = conn.execute("DELETE FROM automation_history WHERE profile_id=?", (profile_id,))
            deleted = int(cur.rowcount or 0)
    return ok({"deleted": deleted, "cleanup": cleanup_summary()})





@bp.post("/cleanup/poller-diagnostics")
def cleanup_poller_diagnostics():
    profile = request_profile(require_write=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    profile_id = int(profile["id"])
    # Note: This cleanup clears only in-memory poller diagnostics; polling, settings and torrent state are preserved.
    runtime = poller_control.reset_runtime_stats(profile_id)
    return ok({"deleted": {"poller_runtime_counters": 1}, "runtime": runtime, "cleanup": cleanup_summary()})

@bp.post("/cleanup/all")
def cleanup_all():
    active_profile = request_profile(require_write=True)
    active_profile_id = int(active_profile["id"]) if active_profile else 0
    # Note: Full cleanup is now consistently profile-scoped; it no longer clears job history from other profiles.
    deleted_jobs = clear_jobs(profile_id=active_profile_id) if active_profile_id else 0
    deleted_logs = operation_logs.clear(active_profile_id) if active_profile_id else 0
    deleted_planner = download_planner.clear_history(active_profile_id) if active_profile_id else 0
    with connect() as conn:
        exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='smart_queue_history'").fetchone()
        if not exists:
            deleted_smart = 0
        else:
            cur = conn.execute("DELETE FROM smart_queue_history WHERE profile_id=?", (active_profile_id,))
            deleted_smart = int(cur.rowcount or 0)
        exists_auto = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='automation_history'").fetchone()
        if not exists_auto:
            deleted_auto = 0
        else:
            # Note: Full cleanup clears automation history for the active profile, regardless of rule owner.
            cur = conn.execute("DELETE FROM automation_history WHERE profile_id=?", (active_profile_id,))
            deleted_auto = int(cur.rowcount or 0)
    return ok({"deleted": {"jobs": deleted_jobs, "smart_queue_history": deleted_smart, "operation_logs": deleted_logs, "planner_history": deleted_planner, "automation_history": deleted_auto}, "cleanup": cleanup_summary()})



@bp.post("/jobs/<job_id>/cancel")
def jobs_cancel(job_id: str):
    # Note: The acting user is recorded explicitly and running jobs cannot be presented as cancelled without an interrupt primitive.
    require_profile_write(_job_profile_id(job_id))
    try:
        if not cancel_job(job_id, actor_user_id=auth.current_user_id()):
            return jsonify({"ok": False, "error": "Only pending jobs can be cancelled"}), 409
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    return ok({"emergency": False})



@bp.post("/jobs/<job_id>/force")
def jobs_force(job_id: str):
    # Note: Manual force reauthorizes every touched profile and converts scheduler authority into ordinary user authority.
    require_profile_write(_job_profile_id(job_id))
    try:
        if not force_job(job_id, actor_user_id=auth.current_user_id()):
            return jsonify({"ok": False, "error": "Only pending jobs can be forced"}), 400
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    return ok({"job_id": job_id})


@bp.post("/jobs/<job_id>/retry")
def jobs_retry(job_id: str):
    # Note: Manual retry uses the current actor and current RW permissions instead of inheriting the original job trust.
    require_profile_write(_job_profile_id(job_id))
    try:
        if not retry_job(job_id, actor_user_id=auth.current_user_id()):
            return jsonify({"ok": False, "error": "Only failed or cancelled jobs can be retried"}), 400
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    return ok()



def _remote_path_contains(base: str, candidate: str) -> bool:
    base = posixpath.normpath(str(base or "").rstrip("/") or "/")
    candidate = posixpath.normpath(str(candidate or "").rstrip("/") or "/")
    return candidate == base or candidate.startswith(base.rstrip("/") + "/")


def _path_has_cached_torrents(profile_id: int, path: str) -> bool:
    # Note: Kept for single-path callers. Bulk path browser annotation uses a sorted
    # torrent-path index so large folders do not perform dirs * torrents scans.
    if not str(path or "").strip():
        return False
    return any(_remote_path_contains(path, item.get("path") or "") for item in torrent_cache.snapshot(profile_id))


def _build_torrent_path_index(profile_id: int) -> list[str]:
    paths = []
    for item in torrent_cache.snapshot(profile_id):
        path = posixpath.normpath(str(item.get("path") or "").rstrip("/") or "/")
        if path and path != "/":
            paths.append(path)
    return sorted(set(paths))


def _path_index_contains(index: list[str], base: str) -> bool:
    base = posixpath.normpath(str(base or "").rstrip("/") or "/")
    if not base or base == "/" or not index:
        return False
    # "/data/a-b" sorts between "/data/a" and "/data/a/x", so the directory and its content are looked up separately.
    for wanted in (base, base + "/"):
        pos = bisect.bisect_left(index, wanted)
        if pos < len(index) and (index[pos] == base or index[pos].startswith(base + "/")):
            return True
    return False


def _rename_state_for_path(profile: dict, item: dict, torrent_path_index: list[str] | None = None) -> dict:
    item_path = item.get("path") or ""
    if torrent_path_index is None:
        has_torrents = _path_has_cached_torrents(int(profile.get("id") or 0), item_path)
    else:
        has_torrents = _path_index_contains(torrent_path_index, item_path)
    empty_value = item.get("empty")
    empty_unknown = empty_value is None
    item["has_torrents"] = has_torrents
    if has_torrents:
        item["can_rename"] = False
        item["rename_reason"] = "Folder contains a known torrent path"
    elif empty_unknown:
        item["can_rename"] = None
        item["rename_reason"] = "Check if this folder can be renamed"
    else:
        is_empty = bool(empty_value)
        item["can_rename"] = is_empty
        item["rename_reason"] = "Rename folder" if is_empty else "Only empty folders can be renamed"
    return item


def _annotate_path_directories(profile: dict, payload: dict, protected_roots: list[str] | None = None) -> dict:
    # Note: Configured Storage browser roots are shown as navigation entries but never as renameable child directories.
    dirs = payload.get("dirs") or []
    if not dirs:
        return payload
    torrent_path_index = _build_torrent_path_index(int(profile.get("id") or 0))
    protected = {posixpath.normpath(str(root or "").rstrip("/") or "/") for root in (protected_roots or []) if str(root or "").strip()}
    for item in dirs:
        _rename_state_for_path(profile, item, torrent_path_index)
        item_path = posixpath.normpath(str(item.get("path") or "").rstrip("/") or "/")
        if item_path in protected:
            item["can_rename"] = False
            item["rename_reason"] = "Configured storage root"
    return payload


def _path_profile_from_request(*, require_write_access: bool = False):
    profile_id = 0
    try:
        profile_id = int((request.args.get("profile_id") if request.method == "GET" else (request.get_json(silent=True) or {}).get("profile_id")) or 0)
    except Exception:
        profile_id = 0
    profile = preferences.get_profile(profile_id, auth.current_user_id() or default_user_id()) if profile_id else request_profile()
    if profile and require_write_access:
        require_profile_write(profile.get("id"))
    return profile


def _profile_storage_root_candidates(profile: dict) -> list[str]:
    """Return the configured Default path plus additional profile download roots."""
    # Note: Storage browser authorization consumes the shared profile root configuration instead of maintaining a route-local copy.
    return preferences.get_profile_storage_root_candidates(profile)


def _profile_download_roots(profile: dict) -> list[str]:
    """Return physical Storage browser roots currently accessible to the rTorrent OS user."""
    # Note: Shared root resolution uses cd -P through rTorrent so symlink escapes cannot widen the browser authorization boundary.
    # Every root costs a command on the rTorrent host, and one request asks for them up to three times.
    known = g.setdefault("storage_roots", {})
    profile_id = int(profile["id"])
    if profile_id not in known:
        known[profile_id] = preferences.get_profile_storage_roots(profile)
    return known[profile_id]


def _profile_storage_shortcuts(profile: dict, roots: list[str] | None = None) -> list[dict]:
    """Build direct Storage browser shortcuts for the default and additional download roots."""
    # Note: Shortcuts expose only authorized physical roots and identify Default by its resolved path rather than by list position.
    physical_roots = roots if roots is not None else _profile_download_roots(profile)
    if not physical_roots:
        return []
    default_root = ""
    candidates = _profile_storage_root_candidates(profile)
    if candidates:
        try:
            default_root = rtorrent.resolve_accessible_directory(profile, candidates[0])
        except Exception:
            default_root = ""
    shortcuts = []
    for root in physical_roots:
        is_default = bool(default_root and root == default_root)
        label = "Default" if is_default else (posixpath.basename(root.rstrip("/")) or root)
        shortcuts.append({"path": root, "label": label, "default": is_default})
    return shortcuts


def _profile_root_for_path(path: str, roots: list[str]) -> str:
    """Return the outermost authorized root containing a physical browser path."""
    # Note: Choosing the outermost matching root keeps Up navigation usable when an added root intentionally contains the default root.
    matches = [root for root in roots if path_policy.remote_path_inside_roots(path, [root])]
    return min(matches, key=lambda root: (len(root.rstrip("/")), root)) if matches else ""


def _authorized_profile_path(profile: dict, value: str, *, default_to_root: bool = False) -> str:
    """Resolve one existing remote path and require it to stay inside a configured Storage browser root."""
    # Note: Authorization accepts configured lexical paths and physical paths previously returned by the browser, then rechecks the resolved path against physical roots.
    configured_roots = _profile_storage_root_candidates(profile)
    physical_roots = _profile_download_roots(profile)
    if not configured_roots or not physical_roots:
        raise PermissionError("Profile download root is unavailable")
    requested = str(value or "").strip() or (configured_roots[0] if default_to_root else "")
    lexical = path_policy.normalize_remote_path(requested)
    if not lexical or not (
        path_policy.remote_path_inside_roots(lexical, configured_roots)
        or path_policy.remote_path_inside_roots(lexical, physical_roots)
    ):
        raise PermissionError("Path is outside the profile storage roots")
    physical = rtorrent.resolve_accessible_directory(profile, lexical)
    if not path_policy.remote_path_inside_roots(physical, physical_roots):
        raise PermissionError("Path is outside the profile storage roots")
    return physical


@bp.get("/path/default")
def path_default():
    profile = _path_profile_from_request()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    try:
        # Note: The configured rTorrent path remains Default, while a preferred path is accepted only inside Default or an explicitly added profile storage root.
        root = _authorized_profile_path(profile, "", default_to_root=True)
        preferred = str(active_default_download_path(profile) or "")
        try:
            preferred = _authorized_profile_path(profile, preferred)
        except Exception:
            preferred = root
        roots = _profile_download_roots(profile)
        return ok({"path": preferred, "profile_default_path": root, "storage_roots": _profile_storage_shortcuts(profile, roots), "profile_id": int(profile["id"])})
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400



@bp.get("/path/browse")
def path_browse():
    profile = _path_profile_from_request()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    base = request.args.get("path") or ""
    search = request.args.get("search") or ""
    max_dirs = request.args.get("max_dirs")
    cache_only = str(request.args.get("cache_only") or "").lower() in {"1", "true", "yes"}
    force_refresh = str(request.args.get("refresh") or "").lower() in {"1", "true", "yes"}
    if str(request.args.get("all") or "").lower() in {"1", "true", "yes"}:
        max_dirs = "0"
    try:
        parsed_max_dirs = int(max_dirs) if max_dirs not in {None, ""} else None
    except Exception:
        parsed_max_dirs = None
    try:
        # Note: Storage browsing is limited to Default plus profile-configured download roots; rTorrent permissions still decide whether each directory can actually be opened.
        base = _authorized_profile_path(profile, base, default_to_root=True)
        roots = _profile_download_roots(profile)
        payload = _annotate_path_directories(profile, rtorrent.browse_path(profile, base, max_dirs=parsed_max_dirs, search=search, cache_only=cache_only, force_refresh=force_refresh), roots)
        current = str(payload.get("path") or base)
        active_root = _profile_root_for_path(current, roots) or current
        parent = str(payload.get("parent") or current)
        if not path_policy.remote_path_inside_roots(parent, roots):
            parent = current
        payload["parent"] = parent
        payload["root"] = active_root
        payload["allowed_roots"] = roots
        payload["storage_roots"] = _profile_storage_shortcuts(profile, roots)
        payload["outside_root_browse_allowed"] = False
        return ok(payload)
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except rtorrent.PathBrowseTimeoutError as exc:
        # Note: A dedicated 504 distinguishes a bounded remote filesystem timeout from invalid path input.
        return jsonify({"ok": False, "error": str(exc), "timeout": True}), 504
    except rtorrent.PathBrowseBusyError as exc:
        # Note: Only one remote browse scan is allowed per rTorrent host user to avoid overlapping disk walks.
        return jsonify({"ok": False, "error": str(exc), "busy": True}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.post("/path/directories")
def path_directory_create():
    profile = _path_profile_from_request(require_write_access=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    try:
        # Note: Folder creation is allowed inside any configured profile storage root and still requires the rTorrent OS user to have filesystem write permission.
        parent = _authorized_profile_path(profile, data.get("parent") or "", default_to_root=True)
        result = rtorrent.create_directory(profile, parent, data.get("name") or "")
        return ok({"directory": result})
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.post("/path/directories/check-rename")
def path_directory_check_rename():
    # Note: Rename eligibility is a read-only filesystem check; actual rename still requires RW.
    profile = _path_profile_from_request(require_write_access=False)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    try:
        # Note: Large directory listings skip per-folder empty checks; lazy checks use the same configured storage-root boundary as normal browsing.
        checked_path = _authorized_profile_path(profile, data.get("path") or "")
        if checked_path in _profile_download_roots(profile):
            raise ValueError("Cannot rename a configured storage root")
        result = rtorrent.check_directory_rename_state(profile, checked_path)
        result = _rename_state_for_path(profile, result)
        return ok({"directory": result})
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.post("/path/directories/rename")
def path_directory_rename():
    profile = _path_profile_from_request(require_write_access=True)
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    try:
        # Note: Eligible empty folders may be renamed only inside configured storage roots and only when the rTorrent OS user can perform the operation.
        path = _authorized_profile_path(profile, data.get("path") or "")
        if path in _profile_download_roots(profile):
            raise ValueError("Cannot rename a configured storage root")
        if _path_has_cached_torrents(int(profile.get("id") or 0), path):
            return jsonify({"ok": False, "error": "Directory contains a known torrent path"}), 400
        # Note: The service still verifies that the remote directory is empty and that the rTorrent OS user can complete the rename.
        result = rtorrent.rename_empty_directory(profile, path, data.get("new_name") or "")
        return ok({"directory": result})
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400



@bp.get('/rtorrent-config')
def rtorrent_config_get():
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        config = rtorrent.get_config(profile)
        if not is_admin():
            for field in config['fields']:
                field['readonly'] = bool(field.get('readonly')) or field['key'] in user_paths.ADMIN_CONFIG_KEYS
        return ok({'config': config})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500


@bp.post('/rtorrent-config')
def rtorrent_config_save():
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        data = request.get_json(silent=True) or {}
        user_paths.require_config_allowed([*(data.get('values') or {}), *(data.get('clear_keys') or [])], auth.current_user_id())
        result = rtorrent.set_config(profile, data.get('values') or {}, bool(data.get('apply_now', True)), bool(data.get('apply_on_start')), data.get('clear_keys') or [])
        if not result.get('ok'):
            labels = {field['key']: field['label'] for field in rtorrent.RTORRENT_CONFIG_FIELDS}
            failed = '; '.join(f"{labels.get(item['key'], item['key'])}: {item['error']}" for item in result.get('errors') or [])
            return jsonify({'ok': False, 'error': f"{len(result.get('updated') or [])} setting(s) were saved, these were not: {failed}", 'result': result}), 400
        return ok({'result': result})
    except PermissionError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 403
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500




@bp.post('/rtorrent-config/reset')
def rtorrent_config_reset():
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        # Note: This clears only pyTorrent-saved interface overrides and then reloads live rTorrent values.
        return ok({'config': rtorrent.reset_config_overrides(profile)})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@bp.get('/rtorrent-config/suggestions')
def rtorrent_config_suggestions():
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        return ok({'suggestions': rtorrent.suggestions(profile, len(torrent_cache.snapshot(int(profile['id']))))})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500


@bp.post('/rtorrent-config/generate')
def rtorrent_config_generate():
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        data = request.get_json(silent=True) or {}
        return ok({'config_text': rtorrent.generate_config_text(data.get('values') or {}, profile)})
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500


@bp.get('/traffic/history')
def traffic_history_get():
    from ..services import traffic_history
    profile = request_profile()
    if not profile:
        return ok({'history': {'range': request.args.get('range') or '7d', 'bucket': 'day', 'rows': []}})
    range_name = request.args.get('range') or '7d'
    try:
        # Note: History reads are side-effect free; the background/foreground poller is the single writer so opening a chart cannot duplicate or timestamp stale speed samples.
        return ok({'history': traffic_history.history(
            profile['id'], range_name, request.args.get('tz') or '', request.args.get('tz_offset', 0, type=int))})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc), 'history': {'range': range_name, 'rows': []}})

