from __future__ import annotations
import logging
import threading
from ..db import connect
from . import operation_logs, rtorrent

LOGGER = logging.getLogger(__name__)

_started = False
_start_lock = threading.Lock()
_applied_processes: dict[int, tuple[str, int]] = {}
_last_status: dict[int, str] = {}


def _profiles() -> list[dict]:
    """Read all configured profiles because startup work has no browser user session."""
    with connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM rtorrent_profiles ORDER BY id").fetchall()]


def _log_status(profile: dict, status: str, message: str, *, error: str = "", result: dict | None = None) -> None:
    """Write meaningful startup config state changes as system operations."""
    profile_id = int(profile.get("id") or 0)
    if status in {"waiting", "failed"} and _last_status.get(profile_id) == status:
        return
    _last_status[profile_id] = status
    operation_logs.record(
        profile_id,
        "rtorrent_config_startup",
        message,
        severity="warning" if error else "info",
        source="system",
        action="rtorrent_config",
        details={"status": status, "error": error, "result": result or {}},
        actor_type="system",
    )




def _has_startup_overrides(profile_id: int) -> bool:
    """Return true only when this profile has overrides explicitly marked for startup apply."""
    if not profile_id:
        return False
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM rtorrent_config_overrides WHERE profile_id=? AND apply_on_start=1 LIMIT 1",
            (int(profile_id),),
        ).fetchone()
    return bool(row)


def _apply_profile(socketio, profile: dict) -> None:
    """Apply the saved settings once for every start of rTorrent."""
    profile_id = int(profile.get("id") or 0)
    if not profile_id or not _has_startup_overrides(profile_id):
        _applied_processes.pop(profile_id, None)
        return
    try:
        # A new process id means that rTorrent was restarted and lost everything set at runtime.
        process = (str(profile.get("scgi_url") or ""), int(rtorrent.client_for(profile).call("system.pid")))
        if _applied_processes.get(profile_id) == process:
            return
        result = rtorrent.apply_startup_overrides(profile)
    except rtorrent.RtorrentUnavailableError as exc:
        _log_status(profile, "waiting", f"rTorrent config apply is waiting for connection: {exc}", error=str(exc))
        return
    _applied_processes[profile_id] = process
    if result.get("skipped"):
        return
    errors = result.get("errors") or []
    message = "Saved rTorrent startup settings applied"
    if errors:
        message = "rTorrent rejected some saved startup settings: " + ", ".join(str(item.get("key")) for item in errors)
    _log_status(profile, "applied", message, error=str(errors[0].get("error")) if errors else "", result=result)
    socketio.emit("rtorrent_config_applied", {"profile_id": profile_id, "result": result}, to=f"profile:{profile_id}")


def schedule_startup_config_apply(socketio, delay_seconds: int = 15, retry_seconds: int = 30) -> None:
    """Keep the saved settings applied, also after a later restart of rTorrent. No browser is needed."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True

    def apply(profile: dict) -> None:
        try:
            _apply_profile(socketio, profile)
        except Exception as exc:
            LOGGER.exception("Saved rTorrent settings of profile %s could not be applied", profile.get("id"))
            _log_status(profile, "failed", f"Saved rTorrent settings could not be applied: {exc}", error=str(exc))

    def runner() -> None:
        socketio.sleep(max(0, int(delay_seconds)))
        while True:
            try:
                for profile in _profiles():
                    apply(profile)
            except Exception:
                LOGGER.exception("Saved rTorrent settings could not be read")
            socketio.sleep(max(5, int(retry_seconds)))

    socketio.start_background_task(runner)
