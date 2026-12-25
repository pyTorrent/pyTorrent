from __future__ import annotations
import json
import logging
import threading
import time
from flask import request
from flask_socketio import emit, join_room, leave_room, disconnect
from .preferences import active_profile, get_profile
from ..db import default_user_id
from .torrent_cache import torrent_cache
from .torrent_summary import cached_summary
from .frontend_assets import static_hash
from . import rtorrent, smart_queue, traffic_history, torrent_stats, auth, speed_peaks, poller_control, download_planner, profile_speed_limits, connection_diagnostics, prometheus_metrics, profile_status_cache


LOGGER = logging.getLogger(__name__)


def _profile_room(profile_id: int) -> str:
    return f"profile:{int(profile_id)}"


_POLLER_PROFILES_CACHE: tuple[float, list[dict]] = (0.0, [])
_POLLER_PROFILES_CACHE_LOCK = threading.RLock()
_POLLER_PROFILES_CACHE_TTL_SECONDS = 2.0


def _poller_profiles() -> list[dict]:
    # Note: The scheduler reuses a short in-memory profile list so its sub-second wake loop does not repeatedly query SQLite.
    global _POLLER_PROFILES_CACHE
    now = time.monotonic()
    with _POLLER_PROFILES_CACHE_LOCK:
        cached_at, cached_rows = _POLLER_PROFILES_CACHE
        if cached_at and now - cached_at < _POLLER_PROFILES_CACHE_TTL_SECONDS:
            return [dict(row) for row in cached_rows]
    from ..db import connect
    with connect() as conn:
        rows = conn.execute("SELECT * FROM rtorrent_profiles ORDER BY id").fetchall()
    rows = [dict(row) for row in rows]
    with _POLLER_PROFILES_CACHE_LOCK:
        _POLLER_PROFILES_CACHE = (now, rows)
    return [dict(row) for row in rows]


def invalidate_poller_profiles_cache() -> int:
    """Drop the process-local profile list snapshot after profile configuration changes."""
    # Note: Profile create/edit/delete/restore must reach the background poller immediately while normal scheduler wake-ups still reuse RAM.
    global _POLLER_PROFILES_CACHE
    with _POLLER_PROFILES_CACHE_LOCK:
        removed = len(_POLLER_PROFILES_CACHE[1])
        _POLLER_PROFILES_CACHE = (0.0, [])
    return removed


def emit_profile_event(socketio, event: str, payload: dict, profile_id: int) -> None:
    scoped_payload = {**(payload or {}), "profile_id": int(profile_id)}
    socketio.emit(event, scoped_payload, to=_profile_room(profile_id))


def _payload_size(payload) -> int:
    """Estimate how much is sent. Long lists are sampled, because encoding them twice is what makes a poll slow."""
    if not isinstance(payload, dict):
        return len(json.dumps(payload, default=str))
    size = 2
    for key, value in payload.items():
        size += len(key) + 6
        if isinstance(value, list) and len(value) > 50:
            sample = value[::max(1, len(value) // 25)]
            size += len(json.dumps(sample, default=str)) * len(value) // len(sample)
        else:
            size += len(json.dumps(value, default=str))
    return size


def _emit_profile(socketio, event: str, payload: dict, profile_id: int) -> None:
    emit_profile_event(socketio, event, payload, profile_id)


def _rtorrent_error_text(error) -> str:
    return rtorrent.rtorrent_error_message(error)


def _rtorrent_transport_unavailable(error) -> bool:
    # Note: Background work uses the same transport classification as the SCGI client so one failed lane can stop same-tick follow-up pressure.
    return bool(error) and rtorrent.is_rtorrent_unavailable_error(error)


_speed_limits_applied: dict[int, tuple] = {}

def invalidate_profile_poller_runtime(profile_id: int) -> int:
    """Drop endpoint-specific poller markers for one profile."""
    # Note: A profile repointed to another rTorrent must reapply its configured limits instead of trusting the previous endpoint's applied marker.
    return 1 if _speed_limits_applied.pop(int(profile_id or 0), None) is not None else 0


_socket_profiles: dict[str, int] = {}
_profile_socket_counts: dict[int, int] = {}
_socket_logins: dict[str, tuple[int, str]] = {}
_LOGIN_CHECK_SECONDS = 10.0
_socket_profile_lock = threading.Lock()



def _register_profile_socket(profile_id: int) -> None:
    sid = str(getattr(request, "sid", "") or "")
    if not sid:
        return
    profile_id = int(profile_id)
    login = auth.login_snapshot()
    with _socket_profile_lock:
        _socket_logins[sid] = login
        previous = _socket_profiles.get(sid)
        if previous == profile_id:
            return
        if previous:
            _profile_socket_counts[previous] = max(0, int(_profile_socket_counts.get(previous, 0) or 0) - 1)
            poller_control.set_connected_clients(previous, _profile_socket_counts[previous])
        _socket_profiles[sid] = profile_id
        _profile_socket_counts[profile_id] = int(_profile_socket_counts.get(profile_id, 0) or 0) + 1
        poller_control.set_connected_clients(profile_id, _profile_socket_counts[profile_id])


def _unregister_profile_socket() -> None:
    sid = str(getattr(request, "sid", "") or "")
    if not sid:
        return
    with _socket_profile_lock:
        _socket_logins.pop(sid, None)
        profile_id = _socket_profiles.pop(sid, None)
        if not profile_id:
            return
        _profile_socket_counts[profile_id] = max(0, int(_profile_socket_counts.get(profile_id, 0) or 0) - 1)
        poller_control.set_connected_clients(profile_id, _profile_socket_counts[profile_id])


def _disconnect_outdated_logins(socketio) -> None:
    """End connections whose user lost the profile, was blocked or got a new password since they were made."""
    if not auth.enabled():
        return
    with _socket_profile_lock:
        sockets = [(sid, _socket_logins.get(sid, (0, "")), profile_id) for sid, profile_id in _socket_profiles.items()]
    valid: dict[tuple, bool] = {}
    for sid, login, profile_id in sockets:
        key = (login, profile_id)
        if key not in valid:
            valid[key] = auth.login_still_valid(login, profile_id)
        if not valid[key]:
            socketio.server.disconnect(sid, namespace="/")


def _apply_configured_speed_limits(profile: dict) -> None:
    """Send the saved limits of a profile to rTorrent once per change and after each rTorrent outage."""
    profile_id = int(profile.get("id") or 0)
    limits = profile_speed_limits.get_limits(profile_id)
    if not limits.get("configured"):
        return
    # A direction limited by the Download Planner belongs to the planner until its plan ends.
    planned = download_planner.planner_limited(profile_id)
    key = tuple(None if name in planned else int(limits.get(name) or 0) for name in ("down", "up"))
    if _speed_limits_applied.get(profile_id) == key:
        return
    rtorrent.set_limits(profile, *key)
    _speed_limits_applied[profile_id] = key


def _run_queue_profile_tasks(socketio, profile: dict, profile_id: int, settings: dict | None = None) -> None:
    state = poller_control.state_for(profile_id)
    settings = poller_control.normalize_settings(settings or poller_control.get_settings(profile_id))
    profile_user_id = int(profile.get("user_id") or default_user_id())
    try:
        try:
            # Note: When the main poller already proved SCGI unavailable, defer automatic queue work instead of adding another retry chain.
            if _rtorrent_transport_unavailable(torrent_cache.error(profile_id)):
                return
            queue_snapshot = torrent_cache.snapshot(profile_id) if torrent_cache.age_seconds(profile_id) is not None else None
            # Note: Automatic Smart Queue reuses the poller's snapshot to avoid an extra full d.multicall2 every queue tick.
            result = smart_queue.check(profile, user_id=profile_user_id, force=False, cleanup_disabled=bool(settings.get("run_smart_queue_cleanup_while_disabled")), torrents_snapshot=queue_snapshot)
            if result.get("enabled") and not result.get("cooldown_skipped") and not result.get("planner_paused"):
                _emit_profile(socketio, "smart_queue_update", result, profile_id)
                if result.get("stopped") or result.get("started"):
                    queue_diff = torrent_cache.refresh(profile)
                    if queue_diff.get("ok"):
                        payload = {**queue_diff, "summary": cached_summary(profile_id, torrent_cache.snapshot(profile_id), force=True)}
                        _emit_profile(socketio, "torrent_patch", payload, profile_id)
        except Exception as exc:
            _emit_profile(socketio, "smart_queue_update", {"ok": False, "profile_id": profile_id, "error": str(exc)}, profile_id)
    finally:
        state.queue_task_running = False


def _run_slow_profile_tasks(socketio, profile: dict, profile_id: int, settings: dict | None = None) -> None:
    state = poller_control.state_for(profile_id)
    try:
        # Note: Slow background features cannot succeed without SCGI, so defer them after a confirmed transport failure and retry on a later cycle.
        if _rtorrent_transport_unavailable(torrent_cache.error(profile_id)):
            return
        try:
            torrent_stats.queue_refresh(socketio, profile, force=False, room=_profile_room(profile_id))
        except Exception as exc:
            _emit_profile(socketio, "torrent_stats_update", {"ok": False, "profile_id": profile_id, "error": str(exc)}, profile_id)
        # Note: Automation Rules and Download Planner are owned by their dedicated schedulers; the WebSocket poller only refreshes cache/stat data.
    finally:
        state.slow_task_running = False


def _live_state_from_rows(profile_id: int, rows: list[dict]) -> tuple[bool, dict]:
    """Return activity state and aggregate transfer speeds in one cache pass."""
    down_rate = 0
    up_rate = 0
    active = False
    for row in rows or []:
        try:
            row_down = int(row.get("down_rate") or 0)
            row_up = int(row.get("up_rate") or 0)
            down_rate += row_down
            up_rate += row_up
            if not active and int(row.get("state") or 0) and (row_down > 0 or row_up > 0):
                active = True
        except Exception:
            continue
    return active, {
        "profile_id": int(profile_id),
        "down_rate": down_rate,
        "up_rate": up_rate,
        "down_rate_h": rtorrent.human_rate(down_rate),
        "up_rate_h": rtorrent.human_rate(up_rate),
        "speed_peaks": speed_peaks.record(profile_id, down_rate, up_rate),
    }


def speed_status_from_rows(profile_id: int, rows: list[dict]) -> dict:
    return _live_state_from_rows(profile_id, rows)[1]


def _live_patch_payload(profile_id: int, live: dict) -> dict | None:
    """Build a torrent-only live patch and suppress no-op websocket frames."""
    updated = live.get("updated") or []
    requires_full_refresh = bool(live.get("requires_full_refresh"))
    if not updated and not requires_full_refresh:
        return None
    return {
        "ok": True,
        "profile_id": int(profile_id),
        "updated": updated,
        "requires_full_refresh": requires_full_refresh,
    }


_started = False
_start_lock = threading.Lock()
_INITIAL_SNAPSHOT_UPGRADE_WAIT_SECONDS = 1.0


def _socket_profile_matches(sid: str, profile_id: int) -> bool:
    with _socket_profile_lock:
        return int(_socket_profiles.get(str(sid), 0) or 0) == int(profile_id)


def _socket_profile_id(sid: str) -> int:
    with _socket_profile_lock:
        return int(_socket_profiles.get(str(sid), 0) or 0)


def _wait_for_websocket_upgrade(socketio, sid: str, timeout: float = _INITIAL_SNAPSHOT_UPGRADE_WAIT_SECONDS) -> str:
    """Briefly prefer a WebSocket upgrade before sending a large initial snapshot.

    Polling remains a fully supported fallback: after the short timeout the snapshot is
    sent on whatever transport is active. This mainly avoids filling the polling
    transport with a multi-megabyte snapshot while Engine.IO is probing WebSocket.
    """
    deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
    transport = "polling"
    while True:
        try:
            transport = str(socketio.server.transport(sid, namespace="/") or "polling")
        except Exception:
            return transport
        if transport == "websocket" or time.monotonic() >= deadline:
            return transport
        socketio.sleep(0.05)


def _reads_list_over_http(options) -> bool:
    """The web interface reads the full list over HTTP, where it is compressed; other clients get it over the socket."""
    return isinstance(options, dict) and options.get("snapshot") == "http"


def _emit_initial_profile_state(socketio, sid: str, profile: dict) -> None:
    profile_id = int(profile.get("id") or 0)
    if not sid or not profile_id:
        return
    _wait_for_websocket_upgrade(socketio, sid)
    # The user may have switched profile or disconnected while the upgrade was pending.
    if _socket_profile_matches(sid, profile_id):
        _emit_profile_state(socketio, sid, profile)


def _emit_profile_state(socketio, sid: str, profile: dict) -> None:
    profile_id = int(profile.get("id") or 0)
    rows = torrent_cache.snapshot(profile_id)
    summary = cached_summary(profile_id, rows)
    speed_status = speed_status_from_rows(profile_id, rows)
    # Note: Metrics reuse values already built for the initial UI snapshot; no additional rTorrent call is made.
    prometheus_metrics.observe_profile(profile)
    prometheus_metrics.observe_torrent_summary(profile, summary)
    prometheus_metrics.observe_speed_status(profile, speed_status)
    settings = poller_control.get_settings(profile_id)
    state = poller_control.state_for(profile_id)
    visible_error = poller_control.user_visible_rtorrent_error(state, settings, torrent_cache.error(profile_id))
    socketio.emit(
        "torrent_snapshot",
        {
            "profile_id": profile_id,
            "torrents": rows,
            "summary": summary,
            "speed_status": speed_status,
            "error": visible_error,
            "cache_ready": torrent_cache.age_seconds(profile_id) is not None,
        },
        to=sid,
    )


def register_socketio_handlers(socketio):

    # Each rTorrent profile gets its own background tick. A stopped/slow SCGI endpoint must
    # never block polling or profile switching for another working profile.
    _profile_poll_lock = threading.Lock()
    _profile_poll_running: set[int] = set()

    def _poll_profile(profile: dict, settings: dict, now: float, run_live: bool, run_list: bool, run_system: bool, run_slow: bool, run_queue: bool) -> None:
        pid = int(profile["id"])
        state = poller_control.state_for(pid)
        # Note: Remember only profile labels here; the exporter never schedules or wakes the poller.
        prometheus_metrics.observe_profile(profile)
        try:
            tick_started = time.monotonic()
            changed = False
            error = torrent_cache.error(pid)
            ok = not bool(error)
            cache_initialized_before_tick = torrent_cache.age_seconds(pid) is not None
            speed_limit_error = ""
            active = state.last_active
            emitted_payload_size = 0
            rtorrent_call_count = 0
            skipped_emissions = 0
            heartbeat = {"ok": True, "profile_id": pid, "tick": state.tick_count + 1, "error": ""}
            speed_status = None
            speed_status_delivered = False
            live_speed_ready = False
            transport_unavailable = False

            try:
                # Note: Persisted speed-limit application is isolated from data polling. A bad/unavailable
                # throttle RPC must not prevent the torrent snapshot from loading or recovering.
                try:
                    _apply_configured_speed_limits(profile)
                except Exception as exc:
                    speed_limit_error = _rtorrent_error_text(exc)
                    transport_unavailable = _rtorrent_transport_unavailable(speed_limit_error)
                    if transport_unavailable:
                        # Note: A failed limit RPC already served as this cycle's SCGI probe; timestamp it so recovery backoff is respected.
                        state.last_live_at = now
                rows = torrent_cache.snapshot(pid)

                if run_live and not transport_unavailable:
                    live_started = time.monotonic()
                    live = torrent_cache.refresh_live(profile)
                    rtorrent_call_count += 1
                    state.last_live_at = now
                    ok = bool(live.get("ok"))
                    error = str(live.get("error") or "")
                    poller_control.mark_live_poll(state, live_started, ok, error, len(live.get("updated") or []), bool(live.get("requires_full_refresh")))
                    # Note: SCGI timing is recorded from this existing live request; diagnostics do not generate a second request.
                    connection_diagnostics.record_scgi_activity(pid, "live", ok, state.last_live_duration_ms, error)
                    rows = torrent_cache.snapshot(pid)
                    if live.get("ok"):
                        active, speed_status = _live_state_from_rows(pid, rows)
                        prometheus_metrics.observe_speed_status(profile, speed_status)
                        live_speed_ready = True
                        updated = live.get("updated") or []
                        requires_full_refresh = bool(live.get("requires_full_refresh"))
                        payload = _live_patch_payload(pid, live)
                        if payload:
                            changed = changed or bool(updated)
                            emitted_payload_size += _payload_size(payload)
                            _emit_profile(socketio, "torrent_live_patch", payload, pid)
                        else:
                            skipped_emissions += 1
                        if requires_full_refresh:
                            state.last_list_at = 0.0
                            run_list = True
                    # Note: Failed live polls remain in diagnostics/cache; user notification is decided once the whole tick is evaluated.
                    transport_unavailable = (not ok) and _rtorrent_transport_unavailable(error)

                if run_list and not transport_unavailable:
                    list_started = time.monotonic()
                    diff = torrent_cache.refresh(profile)
                    rtorrent_call_count += 1
                    state.last_list_at = now
                    ok = bool(diff.get("ok"))
                    error = str(diff.get("error") or "")
                    poller_control.mark_list_poll(state, list_started, ok, error, len(diff.get("added") or []), len(diff.get("updated") or []), len(diff.get("removed") or []))
                    # Note: SCGI timing is recorded from this existing list refresh only.
                    connection_diagnostics.record_scgi_activity(pid, "list", ok, state.last_list_duration_ms, error)
                    rows = torrent_cache.snapshot(pid)
                    if diff.get("ok"):
                        active, speed_status = _live_state_from_rows(pid, rows)
                        prometheus_metrics.observe_speed_status(profile, speed_status)
                    if diff.get("ok") and not cache_initialized_before_tick:
                        changed = True
                        summary = cached_summary(pid, rows, force=True)
                        prometheus_metrics.observe_torrent_summary(profile, summary)
                        payload = {
                            "profile_id": pid,
                            "torrents": rows,
                            "summary": summary,
                            "speed_status": speed_status,
                            "error": "",
                            "cache_ready": True,
                        }
                        emitted_payload_size += _payload_size(payload)
                        _emit_profile(socketio, "torrent_snapshot", payload, pid)
                        speed_status_delivered = True
                    elif diff.get("ok") and (diff["added"] or diff["updated"] or diff["removed"]):
                        changed = True
                        summary = cached_summary(pid, rows, force=True)
                        prometheus_metrics.observe_torrent_summary(profile, summary)
                        payload = {**diff, "summary": summary, "speed_status": speed_status}
                        emitted_payload_size += _payload_size(payload)
                        _emit_profile(socketio, "torrent_patch", payload, pid)
                        speed_status_delivered = True
                    elif diff.get("ok"):
                        skipped_emissions += 1
                    # Note: Failed list polls stay silent here so a later successful operation in the same tick can recover before notification.
                    transport_unavailable = (not ok) and _rtorrent_transport_unavailable(error)

                if live_speed_ready and (not run_system or transport_unavailable) and not speed_status_delivered and speed_status:
                    emitted_payload_size += _payload_size(speed_status)
                    _emit_profile(socketio, "speed_status", speed_status, pid)
                    speed_status_delivered = True

                if run_system and not transport_unavailable:
                    state.last_system_at = now
                    rows = torrent_cache.snapshot(pid)
                    if speed_status is None:
                        speed_status = speed_status_from_rows(pid, rows)
                        prometheus_metrics.observe_speed_status(profile, speed_status)
                    status = rtorrent.system_status(profile, rows, include_disk=False)
                    rtorrent_call_count += 1
                    cached_status = profile_status_cache.get_status(pid) or {}
                    cached_disk = cached_status.get("disk") if isinstance(cached_status.get("disk"), dict) else None
                    # Note: Expensive multi-path disk probes use their dedicated interval; system polls reuse the last profile-scoped disk snapshot between probes.
                    if poller_control.should_disk_poll(now, settings, state) or cached_disk is None:
                        status["disk"] = profile_status_cache.profile_disk_status(profile)
                        state.last_disk_at = now
                    else:
                        status["disk"] = cached_disk
                    if bool(profile.get("is_remote")):
                        try:
                            usage = rtorrent.remote_system_usage(profile)
                            status.update(usage)
                            status["usage_available"] = usage.get("cpu") is not None or usage.get("ram") is not None
                        except Exception as exc:
                            # Note: Keep the last valid usage sample during transient SCGI stalls so a slow host cannot inject a false 0% CPU point.
                            for key in ("cpu", "ram", "load_avg"):
                                if cached_status.get(key) is not None:
                                    status[key] = cached_status.get(key)
                            status["cpu_stale"] = status.get("cpu") is not None
                            status["usage_source"] = "rtorrent-remote"
                            status["usage_available"] = status.get("cpu") is not None or status.get("ram") is not None
                            status["usage_error"] = str(exc)
                    else:
                        # Note: Reuse the process-wide local sampler so WebSocket and HTTP status reads cannot reset each other's CPU baseline or emit first-call zeros.
                        usage = rtorrent.local_system_usage()
                        status.update(usage)
                        status["usage_available"] = usage.get("cpu") is not None or usage.get("ram") is not None
                    status["profile_id"] = pid
                    traffic_history.record(pid, status.get("down_rate", 0), status.get("up_rate", 0), status.get("total_down", 0), status.get("total_up", 0))
                    status["speed_peaks"] = speed_status["speed_peaks"]
                    status["poller"] = poller_control.snapshot(pid)
                    # Note: Persist the already-built poller payload per profile so the UI can switch without waiting for any live SCGI work.
                    status = profile_status_cache.store_status(pid, status) or status
                    # Note: The exporter captures this already-built system payload instead of polling on scrape.
                    prometheus_metrics.observe_system_stats(profile, status)
                    emitted_payload_size += _payload_size(status)
                    _emit_profile(socketio, "system_stats", status, pid)
                    speed_status_delivered = True

                if run_queue and not transport_unavailable:
                    state.last_queue_at = now
                    if state.queue_task_running:
                        skipped_emissions += 1
                    else:
                        state.queue_task_running = True
                        socketio.start_background_task(_run_queue_profile_tasks, socketio, dict(profile), pid, dict(settings))

                if run_slow and not transport_unavailable:
                    state.last_slow_at = now
                    if state.slow_task_running:
                        skipped_emissions += 1
                    else:
                        state.slow_task_running = True
                        socketio.start_background_task(_run_slow_profile_tasks, socketio, dict(profile), pid, dict(settings))
                if speed_limit_error and ok:
                    ok = False
                    error = speed_limit_error
            except Exception as exc:
                ok = False
                error = _rtorrent_error_text(exc)
                # Preserve fast speed updates when another task in the same tick fails before system_stats is emitted.
                if live_speed_ready and speed_status and not speed_status_delivered:
                    emitted_payload_size += _payload_size(speed_status)
                    _emit_profile(socketio, "speed_status", speed_status, pid)
                    speed_status_delivered = True

            if not ok:
                # rTorrent may come back as a new process with the limits from its own configuration.
                _speed_limits_applied.pop(pid, None)
            runtime = poller_control.mark_tick(state, tick_started, active=active, ok=ok, error=error, emitted_payload_size=emitted_payload_size, rtorrent_call_count=rtorrent_call_count, skipped_emissions=skipped_emissions, settings=settings)
            visible_error = poller_control.user_visible_rtorrent_error(state, settings, error)
            if poller_control.should_emit_rtorrent_error(state, settings, error):
                _emit_profile(socketio, "rtorrent_error", {"profile_id": pid, "error": error, "consecutive_failures": state.error_count}, pid)
            heartbeat.update({"ok": ok, "error": visible_error, "active": active, "poller": runtime})
            if poller_control.should_heartbeat(time.monotonic(), settings, state, changed):
                state.last_heartbeat_at = time.monotonic()
                _emit_profile(socketio, "heartbeat", heartbeat, pid)
        finally:
            with _profile_poll_lock:
                _profile_poll_running.discard(pid)

    def poll_due_profiles() -> float:
        """Start the lanes that are due and return the time until the next one."""
        loop_started = time.monotonic()
        next_sleep = 10.0
        for profile in _poller_profiles():
            if not profile:
                continue
            pid = int(profile["id"])
            settings = poller_control.get_settings(pid)
            state = poller_control.state_for(pid)
            now = time.monotonic()
            live_interval = poller_control.effective_live_interval(settings, state)
            transport_backoff = (not state.last_ok) and _rtorrent_transport_unavailable(state.last_error)
            if transport_backoff:
                # Note: During a confirmed SCGI outage only the live poll acts as the recovery probe; other background lanes stay quiet until it succeeds.
                next_sleep = min(
                    next_sleep,
                    max(poller_control.MIN_POLL_INTERVAL_SECONDS, live_interval - (now - state.last_live_at)),
                )
            else:
                list_interval = poller_control.effective_list_interval(settings, state)
                next_sleep = min(
                    next_sleep,
                    max(poller_control.MIN_POLL_INTERVAL_SECONDS, live_interval - (now - state.last_live_at)),
                    max(poller_control.MIN_POLL_INTERVAL_SECONDS, list_interval - (now - state.last_list_at)),
                    max(poller_control.MIN_POLL_INTERVAL_SECONDS, poller_control.effective_system_interval(settings, state) - (now - state.last_system_at)),
                    max(poller_control.MIN_POLL_INTERVAL_SECONDS, poller_control.effective_slow_interval(settings, state) - (now - state.last_slow_at)),
                    max(poller_control.MIN_POLL_INTERVAL_SECONDS, poller_control.effective_queue_interval(settings, state) - (now - state.last_queue_at)),
                )

            run_live = poller_control.should_live_poll(now, settings, state)
            run_list = False if transport_backoff else poller_control.should_list_poll(now, settings, state)
            run_system = False if transport_backoff else poller_control.should_system_poll(now, settings, state)
            run_slow = False if transport_backoff else poller_control.should_slow_poll(now, settings, state)
            run_queue = False if transport_backoff else poller_control.should_queue_poll(now, settings, state)
            if not (run_live or run_list or run_system or run_slow or run_queue):
                continue

            with _profile_poll_lock:
                if pid in _profile_poll_running:
                    continue
                _profile_poll_running.add(pid)
            try:
                socketio.start_background_task(
                    _poll_profile,
                    dict(profile),
                    dict(settings),
                    now,
                    run_live,
                    run_list,
                    run_system,
                    run_slow,
                    run_queue,
                )
            except Exception:
                with _profile_poll_lock:
                    _profile_poll_running.discard(pid)
                raise

        return max(poller_control.MIN_POLL_INTERVAL_SECONDS, min(10.0, next_sleep - (time.monotonic() - loop_started)))

    def poller():
        checked_at = 0.0
        while True:
            try:
                if time.monotonic() - checked_at >= _LOGIN_CHECK_SECONDS:
                    checked_at = time.monotonic()
                    _disconnect_outdated_logins(socketio)
                wait = poll_due_profiles()
            except Exception:
                # A locked database or a broken profile row must not end polling for the whole process.
                LOGGER.exception("Poller pass failed")
                wait = 5.0
            socketio.sleep(wait)

    def ensure_poller_started():
        global _started
        with _start_lock:
            if not _started:
                socketio.start_background_task(poller)
                _started = True

    @socketio.on("connect")
    def handle_connect(options=None):
        ensure_poller_started()
        if auth.enabled() and not auth.ensure_request_user():
            disconnect()
            return False
        profile = active_profile()
        if profile:
            join_room(_profile_room(profile["id"]))
            _register_profile_socket(int(profile["id"]))
        emit("connected", {"ok": True, "profile": auth.public_profile(profile), "static_hash": static_hash()})
        if not profile:
            emit("profile_required", {"ok": True, "profiles": []})
            return
        # Note: Never block the Socket.IO connect handler on rTorrent. The background poller applies
        # configured limits and refreshes data independently, even while SCGI is unavailable.
        poller_control.request_immediate_poll(int(profile["id"]))
        # The snapshot can be very large on installations with tens of thousands of torrents.
        # Defer it briefly so Engine.IO can finish its polling -> WebSocket probe first.
        if not _reads_list_over_http(options):
            socketio.start_background_task(_emit_initial_profile_state, socketio, str(request.sid), dict(profile))
        emit("poller_settings", {"profile_id": int(profile["id"]), "settings": poller_control.get_settings(int(profile["id"])), "runtime": poller_control.snapshot(int(profile["id"]))})
        emit("download_plan_update", {"profile_id": int(profile["id"]), "settings": download_planner.get_settings(int(profile["id"]))})

    @socketio.on("disconnect")
    def handle_disconnect(reason=None):
        _unregister_profile_socket()

    @socketio.on("select_profile")
    def handle_select_profile(data):
        if auth.enabled() and not auth.ensure_request_user():
            disconnect()
            return
        profile_id = int((data or {}).get("profile_id") or 0)
        if not profile_id:
            emit("profile_required", {"ok": True, "profiles": []})
            return
        profile = get_profile(profile_id)
        if not profile:
            emit("rtorrent_error", {"error": "Profile access denied or profile does not exist"})
            return

        # The HTTP activate call may already have changed active_profile() before this WebSocket event arrives.
        # Use the socket registry as the source of truth so the client really leaves the previous profile room.
        sid = str(getattr(request, "sid", "") or "")
        previous_profile_id = _socket_profile_id(sid)
        if previous_profile_id and previous_profile_id != profile_id:
            leave_room(_profile_room(previous_profile_id))
        join_room(_profile_room(profile_id))
        _register_profile_socket(profile_id)
        # Note: Profile selection must stay responsive with a stopped rTorrent. Return cached state now
        # and let the process-wide poller perform SCGI work asynchronously.
        if not _reads_list_over_http(data):
            _emit_profile_state(socketio, sid, profile)
        poller_control.request_immediate_poll(profile_id)
        emit("poller_settings", {"profile_id": profile_id, "settings": poller_control.get_settings(profile_id), "runtime": poller_control.snapshot(profile_id)})
        emit("download_plan_update", {"profile_id": profile_id, "settings": download_planner.get_settings(profile_id)})
        # The answer tells the browser that it receives changes from now on, so a list read later misses none.
        return {"ok": True, "profile_id": profile_id}

    # Start browser-independent polling only after all Socket.IO handlers are registered.
    ensure_poller_started()
