from __future__ import annotations
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from ..db import connect, default_user_id, utcnow
from . import alerts, auth, operation_logs, profile_speed_limits, rtorrent

LOGGER = logging.getLogger(__name__)
PLANNER_STARTUP_DELAY_SECONDS = 60
_APP_STARTED_AT = time.monotonic()

DEFAULTS = {
    "enabled": False,
    "name": "Default download plan",
    "profile_name": "night mode",
    "dry_run": False,
    "manual_override_until": "",
    "night_only_enabled": False,
    "night_start": "23:00",
    "night_end": "07:00",
    "quiet_hours_enabled": False,
    "quiet_start": "22:00",
    "quiet_end": "06:00",
    "weekday_down": 0,
    "weekday_up": 0,
    "weekend_down": 0,
    "weekend_up": 0,
    "hourly_schedule_enabled": False,
    "hourly_schedule": [],
    "auto_pause_cpu_enabled": False,
    "auto_pause_cpu_percent": 90,
    "auto_pause_disk_enabled": False,
    "auto_pause_disk_percent": 95,
    "network_protection_enabled": False,
    "network_max_down": 0,
    "network_max_up": 0,
    "load_protection_enabled": False,
    "load_cpu_percent": 95,
    "auto_resume": True,
    "auto_resume_grace_seconds": 0,
    "check_interval_seconds": 30,
}

_LAST_RUN: dict[int, float] = {}
_LAST_LIMITS: dict[int, tuple] = {}
_LAST_DRY_RUN: dict[int, tuple] = {}
_PAUSE_ENDED_AT: dict[int, float] = {}
_RTORRENT_PIDS: dict[int, int] = {}
_HIGH_CPU_SINCE: dict[int, float] = {}
_PAUSE_REASONS: dict[int, list[str]] = {}
_PLANNER_CONNECTION_STATUS: dict[int, str] = {}
_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()
_PROFILE_LOCKS: dict[int, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()


def reset_runtime_state(profile_id: int) -> None:
    """Forget endpoint-specific planner throttling state without changing persisted settings/history."""
    # Note: Repointing/restoring a profile must re-evaluate immediately and reapply limits to the new rTorrent even when the desired numbers match the previous endpoint.
    profile_id = int(profile_id or 0)
    _LAST_RUN.pop(profile_id, None)
    _LAST_LIMITS.pop(profile_id, None)
    _HIGH_CPU_SINCE.pop(profile_id, None)
    _LAST_DRY_RUN.pop(profile_id, None)
    _PAUSE_ENDED_AT.pop(profile_id, None)
    _PAUSE_REASONS.pop(profile_id, None)
    _PLANNER_CONNECTION_STATUS.pop(profile_id, None)


def _profile_lock(profile_id: int) -> threading.Lock:
    """Keep one planner run per profile active at a time."""
    with _PROFILE_LOCKS_GUARD:
        if profile_id not in _PROFILE_LOCKS:
            _PROFILE_LOCKS[profile_id] = threading.Lock()
        return _PROFILE_LOCKS[profile_id]


def _all_profiles() -> list[dict]:
    """Read every configured profile directly from DB for browser-independent background work."""
    with connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM rtorrent_profiles ORDER BY id").fetchall()]


def _audit_user_id(profile: dict) -> int:
    """Return a stable user id for planner audit records."""
    # Note: The audit id does not grant or revoke trusted scheduler execution.
    return int(profile.get("user_id") or default_user_id())


def _rtorrent_ready(profile: dict) -> tuple[bool, str]:
    """Check rTorrent connectivity before the planner evaluates or applies changes."""
    try:
        pid = int(rtorrent.client_for(profile).call("system.pid") or 0)
        if _RTORRENT_PIDS.get(int(profile["id"])) != pid:
            # A restarted rTorrent starts with the limits from its own configuration.
            _RTORRENT_PIDS[int(profile["id"])] = pid
            _LAST_LIMITS.pop(int(profile["id"]), None)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def _log_connection_status(profile: dict, status: str, message: str, *, error: str = "", user_id: int | None = None, system_execution: bool = False) -> None:
    """Record planner connectivity state changes as system operations without noisy repeats."""
    # Note: Background planner records are attributed to the scheduler, while manual checks retain the requesting user.
    profile_id = int(profile.get("id") or 0)
    if _PLANNER_CONNECTION_STATUS.get(profile_id) == status:
        return
    _PLANNER_CONNECTION_STATUS[profile_id] = status
    operation_logs.record(
        profile_id,
        "download_planner_status",
        message,
        severity="warning" if error else "info",
        source="system",
        action="download_planner",
        details={"status": status, "error": error},
        user_id=None if system_execution else (user_id or int(profile.get("user_id") or 0) or None),
        actor_type="system" if system_execution else "user",
    )


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _int(value: Any, default: int = 0, lo: int = 0, hi: int = 10**9) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except Exception:
        return default


def _hourly_schedule(value: Any) -> list[dict]:
    rows = value if isinstance(value, list) else []
    by_hour: dict[int, dict] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        try:
            hour = int(item.get("hour"))
        except Exception:
            continue
        if hour < 0 or hour > 23:
            continue
        by_hour[hour] = {"hour": hour, "down": _int(item.get("down"), 0), "up": _int(item.get("up"), 0)}
    return [by_hour.get(hour, {"hour": hour, "down": 0, "up": 0}) for hour in range(24)]


def _hourly_limit_for(settings: dict, hour: int) -> tuple[int, int] | None:
    if not settings.get("hourly_schedule_enabled"):
        return None
    rows = settings.get("hourly_schedule") or []
    for item in rows:
        if int(item.get("hour", -1)) == int(hour):
            return int(item.get("down") or 0), int(item.get("up") or 0)
    return 0, 0


def _time_minutes(value: str, fallback: str) -> int:
    text = str(value or fallback).strip()
    try:
        hh, mm = text.split(":", 1)
        return max(0, min(1439, int(hh) * 60 + int(mm)))
    except Exception:
        hh, mm = fallback.split(":", 1)
        return int(hh) * 60 + int(mm)


def _in_window(now_min: int, start: str, end: str) -> bool:
    s = _time_minutes(start, "00:00")
    e = _time_minutes(end, "00:00")
    if s == e:
        return True
    if s < e:
        return s <= now_min < e
    return now_min >= s or now_min < e


def normalize(data: dict | None) -> dict:
    raw = {**DEFAULTS, **(data or {})}
    return {
        "enabled": _bool(raw.get("enabled")),
        "name": str(raw.get("name") or DEFAULTS["name"]).strip()[:120],
        "profile_name": str(raw.get("profile_name") or raw.get("name") or DEFAULTS["profile_name"]).strip()[:80],
        "dry_run": _bool(raw.get("dry_run")),
        "manual_override_until": str(raw.get("manual_override_until") or "")[:40],
        "night_only_enabled": _bool(raw.get("night_only_enabled")),
        "night_start": str(raw.get("night_start") or DEFAULTS["night_start"])[:5],
        "night_end": str(raw.get("night_end") or DEFAULTS["night_end"])[:5],
        "quiet_hours_enabled": _bool(raw.get("quiet_hours_enabled")),
        "quiet_start": str(raw.get("quiet_start") or DEFAULTS["quiet_start"])[:5],
        "quiet_end": str(raw.get("quiet_end") or DEFAULTS["quiet_end"])[:5],
        "weekday_down": _int(raw.get("weekday_down"), 0),
        "weekday_up": _int(raw.get("weekday_up"), 0),
        "weekend_down": _int(raw.get("weekend_down"), 0),
        "weekend_up": _int(raw.get("weekend_up"), 0),
        "hourly_schedule_enabled": _bool(raw.get("hourly_schedule_enabled")),
        "hourly_schedule": _hourly_schedule(raw.get("hourly_schedule")),
        "auto_pause_cpu_enabled": _bool(raw.get("auto_pause_cpu_enabled")),
        "auto_pause_cpu_percent": _int(raw.get("auto_pause_cpu_percent"), 90, 1, 100),
        "auto_pause_disk_enabled": _bool(raw.get("auto_pause_disk_enabled")),
        "auto_pause_disk_percent": _int(raw.get("auto_pause_disk_percent"), 95, 1, 100),
        "network_protection_enabled": _bool(raw.get("network_protection_enabled")),
        "network_max_down": _int(raw.get("network_max_down"), 0),
        "network_max_up": _int(raw.get("network_max_up"), 0),
        "load_protection_enabled": _bool(raw.get("load_protection_enabled")),
        "load_cpu_percent": _int(raw.get("load_cpu_percent"), 95, 1, 100),
        "auto_resume": _bool(raw.get("auto_resume")),
        "auto_resume_grace_seconds": _int(raw.get("auto_resume_grace_seconds"), 0, 0, 86400),
        "check_interval_seconds": _int(raw.get("check_interval_seconds"), 30, 10, 3600),
    }


def _row(user_id: int | None, profile_id: int) -> dict | None:
    # Planner configuration is a single shared row per profile; user_id is accepted only for API compatibility.
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM download_plan_settings WHERE profile_id=?",
            (profile_id,),
        ).fetchone()


def _user_label(user_id: int | None) -> str:
    if not user_id:
        return "system"
    with connect() as conn:
        row = conn.execute("SELECT display_name, username, email FROM users WHERE id=?", (int(user_id),)).fetchone()
    if row:
        return str(row.get("display_name") or row.get("username") or row.get("email") or f"user {user_id}")
    return f"user {user_id}"



def _preference_row_for_disk_source(profile_id: int, user_id: int | None = None, system_execution: bool = False) -> dict | None:
    """Read disk-monitor settings with request or trusted scheduler scope."""
    # Note: Shared profile disk settings stay available to background planning after user permission changes.
    from . import preferences
    if system_execution:
        return preferences.get_profile_disk_monitor_preferences(profile_id)
    user_id = user_id or auth.current_user_id() or default_user_id()
    return preferences.get_disk_monitor_preferences(profile_id, user_id)

def _legacy_disk_guard_defaults(profile_id: int, user_id: int | None = None, system_execution: bool = False) -> dict:
    # Note: Legacy planner defaults inherit the same request-or-scheduler scope as current disk settings.
    pref = _preference_row_for_disk_source(profile_id, user_id, system_execution)
    if not pref or not pref.get("disk_monitor_stop_enabled"):
        return {}
    return {
        "enabled": True,
        "auto_pause_disk_enabled": True,
        "auto_pause_disk_percent": _int(pref.get("disk_monitor_stop_threshold"), 95, 1, 100),
        "auto_resume": True,
    }


def _history_key(profile_id: int) -> str:
    return f"download_planner.history.{int(profile_id)}"


def _override_key(profile_id: int) -> str:
    return f"download_planner.override_until.{int(profile_id)}"


def _parse_iso_ts(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        text = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return 0.0


def _override_until(profile_id: int) -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (_override_key(profile_id),)).fetchone()
    return str(row.get("value") or "") if row else ""


def set_manual_override(profile_id: int, seconds: int) -> dict:
    until = ""
    seconds = _int(seconds, 0, 0, 86400)
    if seconds:
        until = datetime.fromtimestamp(time.time() + seconds, tz=timezone.utc).isoformat()
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (_override_key(profile_id), until))
    _LAST_RUN.pop(int(profile_id), None)
    return {"manual_override_until": until, "seconds": seconds}


def _append_history(profile_id: int, event: str, payload: dict | None = None) -> None:
    payload = payload or {}
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (_history_key(profile_id),)).fetchone()
        try:
            items = json.loads(row.get("value") or "[]") if row else []
        except Exception:
            items = []
        items.append({"at": utcnow(), "event": str(event), **payload})
        items = items[-80:]
        conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (_history_key(profile_id), json.dumps(items)))


def _history_items(profile_id: int) -> list[dict]:
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (_history_key(profile_id),)).fetchone()
    try:
        items = json.loads(row.get("value") or "[]") if row else []
    except Exception:
        items = []
    return items if isinstance(items, list) else []


def history(profile_id: int, limit: int = 40) -> list[dict]:
    items = _history_items(profile_id)
    return list(reversed(items[-max(1, min(200, int(limit))):]))


def history_count(profile_id: int) -> int:
    return len(_history_items(profile_id))


def clear_history(profile_id: int) -> int:
    deleted = history_count(profile_id)
    with connect() as conn:
        # Note: Planner history is stored per profile in app_settings; clearing it does not change saved Planner rules.
        conn.execute("DELETE FROM app_settings WHERE key=?", (_history_key(profile_id),))
    return deleted


def _profile_label(settings: dict) -> str:
    return str(settings.get("profile_name") or settings.get("name") or "Planner")


def _next_boundary(now: datetime, settings: dict) -> str:
    """Return when the plan can change next because of the time of day."""
    minutes: set[int] = set()
    if settings.get("hourly_schedule_enabled"):
        minutes.update(hour * 60 for hour in range(24))
    elif (settings["weekday_down"], settings["weekday_up"]) != (settings["weekend_down"], settings["weekend_up"]):
        minutes.add(0)
    if settings.get("night_only_enabled"):
        minutes.update(_time_minutes(settings[key], DEFAULTS[key]) for key in ("night_start", "night_end"))
    if settings.get("quiet_hours_enabled"):
        minutes.update(_time_minutes(settings[key], DEFAULTS[key]) for key in ("quiet_start", "quiet_end"))
    candidates = []
    for minute in minutes:
        at = now.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
        candidates.append(at if at > now else at + timedelta(days=1))
    return min(candidates).isoformat() if candidates else ""


def get_settings(profile_id: int, user_id: int | None = None, system_execution: bool = False) -> dict:
    """Return shared planner settings with legacy fallback under the caller's scope."""
    # Note: Persisted planner rows are profile-bound; only legacy disk defaults need scoped preference access.
    user_id = user_id or auth.current_user_id() or default_user_id()
    row = _row(user_id, profile_id)
    if not row:
        migrated = normalize({**DEFAULTS, **_legacy_disk_guard_defaults(int(profile_id), user_id, system_execution)})
        return {
            **migrated,
            "profile_id": int(profile_id),
            "updated_by_user_id": 0,
            "updated_by_name": "",
            # Backward-compatible aliases; these no longer imply ownership.
            "owner_user_id": 0,
            "owner_name": "",
        }
    try:
        data = json.loads(row.get("settings_json") or "{}")
    except Exception:
        data = {}
    updated_by_user_id = int(row.get("updated_by_user_id") or 0)
    updated_by_name = _user_label(updated_by_user_id) if updated_by_user_id else ""
    settings = {
        **normalize(data),
        "profile_id": int(profile_id),
        "updated_by_user_id": updated_by_user_id,
        "updated_by_name": updated_by_name,
        "owner_user_id": updated_by_user_id,
        "owner_name": updated_by_name,
        "updated_at": row.get("updated_at"),
    }
    # The override is runtime state with its own key; a copy inside the settings could never be cleared.
    settings["manual_override_until"] = _override_until(int(profile_id))
    return settings


def save_settings(profile_id: int, data: dict, user_id: int | None = None) -> dict:
    user_id = user_id or default_user_id()
    if not auth.can_write_profile(int(profile_id), user_id):
        raise PermissionError("No write access to profile")
    settings = {**normalize(data), "manual_override_until": ""}
    now = utcnow()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO download_plan_settings(profile_id, updated_by_user_id, settings_json, updated_at)
            VALUES(?,?,?,?)
            ON CONFLICT(profile_id) DO UPDATE SET
              updated_by_user_id=excluded.updated_by_user_id,
              settings_json=excluded.settings_json,
              updated_at=excluded.updated_at
            """,
            (profile_id, user_id, json.dumps(settings), now),
        )
    updated_by_name = _user_label(user_id)
    _LAST_RUN.pop(int(profile_id), None)
    return {
        **settings,
        "manual_override_until": _override_until(int(profile_id)),
        "profile_id": int(profile_id),
        "updated_by_user_id": int(user_id),
        "updated_by_name": updated_by_name,
        "owner_user_id": int(user_id),
        "owner_name": updated_by_name,
        "updated_at": now,
    }


def _active_downloading_hashes(profile: dict) -> list[str]:
    """Return unfinished torrents that run, or will run as soon as their hash check ends."""
    from .torrent_cache import torrent_cache

    fresh = torrent_cache.refresh_if_stale(profile, 10)
    if not fresh.get("ok"):
        raise RuntimeError(fresh.get("error") or "rTorrent did not return the torrent list")
    return [
        str(row["hash"]) for row in torrent_cache.snapshot(int(profile["id"]))
        if row.get("hash") and int(row.get("state") or 0) and not int(row.get("complete") or 0)
        and not row.get("paused") and row.get("status") != "Error"
        and not str(row.get("after_check") or "").startswith("paused")
    ]


def downloads_blocked(profile_id: int) -> list[str]:
    """Return why the planner keeps downloads paused now, or an empty list. Smart Queue asks before it starts anything."""
    profile_id = int(profile_id or 0)
    if profile_id in _PAUSE_REASONS:
        return list(_PAUSE_REASONS[profile_id])
    # After an application start the planner has not decided yet; paused torrents show that a pause was active.
    settings = get_settings(profile_id, system_execution=True)
    if settings["enabled"] and not settings["dry_run"] and _planned_paused(profile_id):
        return ["startup"]
    return []


def _remember_paused(profile_id: int, hashes: list[str], reason: str) -> None:
    if not hashes:
        return
    now = utcnow()
    with connect() as conn:
        for h in hashes:
            conn.execute(
                "INSERT OR REPLACE INTO download_plan_paused(profile_id,torrent_hash,reason,created_at,updated_at) VALUES(?,?,?,?,?)",
                (profile_id, h, reason, now, now),
            )


def _planned_paused(profile_id: int) -> list[str]:
    with connect() as conn:
        rows = conn.execute("SELECT torrent_hash FROM download_plan_paused WHERE profile_id=?", (profile_id,)).fetchall()
    return [str(row.get("torrent_hash") or "") for row in rows if row.get("torrent_hash")]


def _clear_planned(profile_id: int, hashes: list[str] | None = None) -> None:
    with connect() as conn:
        if hashes is not None:
            conn.executemany("DELETE FROM download_plan_paused WHERE profile_id=? AND torrent_hash=?", [(profile_id, h) for h in hashes])
        else:
            conn.execute("DELETE FROM download_plan_paused WHERE profile_id=?", (profile_id,))


def disk_usage(profile: dict, user_id: int | None = None, system_execution: bool = False) -> dict | None:
    """Read planner disk usage using request or scheduler-visible profile settings."""
    # Note: The rTorrent disk probe is unchanged; only configuration lookup bypasses user permissions for trusted runs.
    profile_id = int(profile.get("id") or 0)
    pref = _preference_row_for_disk_source(profile_id, user_id, system_execution) or {}
    try:
        paths = json.loads(pref.get("disk_monitor_paths_json") or "[]")
    except Exception:
        paths = []
    if not isinstance(paths, list):
        paths = []
    try:
        return rtorrent.disk_usage_for_paths(
            profile,
            [str(p) for p in paths if str(p or "").strip()],
            str(pref.get("disk_monitor_mode") or "default"),
            str(pref.get("disk_monitor_selected_path") or ""),
        )
    except Exception:
        return None


def _disk_percent(profile: dict, user_id: int | None = None, system_execution: bool = False) -> float | None:
    # Note: The authorization scope is forwarded unchanged to the shared disk-usage probe.
    usage = disk_usage(profile, user_id, system_execution)
    if usage and usage.get("ok"):
        return float(usage.get("percent") or 0)
    return None


def evaluate(profile: dict, settings: dict | None = None, now: datetime | None = None, user_id: int | None = None, system_execution: bool = False) -> dict:
    """Evaluate a planner decision without applying rTorrent mutations."""
    # Note: Disk-protection inputs use the same authorization scope as the surrounding manual or scheduler run.
    settings = normalize(settings or get_settings(int(profile.get("id") or 0), user_id, system_execution))
    now = now or datetime.now().astimezone()
    override_until = settings.get("manual_override_until") or _override_until(int(profile.get("id") or 0))
    override_active = bool(_parse_iso_ts(override_until) > time.time())
    now_min = now.hour * 60 + now.minute
    weekend = now.weekday() >= 5
    reasons: list[str] = []
    pause_downloads = False
    quiet = bool(settings["quiet_hours_enabled"] and _in_window(now_min, settings["quiet_start"], settings["quiet_end"]))
    in_night = _in_window(now_min, settings["night_start"], settings["night_end"])
    if quiet:
        pause_downloads = True
        reasons.append("quiet_hours")
    if settings["night_only_enabled"] and not in_night:
        pause_downloads = True
        reasons.append("outside_night_window")
    hourly_limits = _hourly_limit_for(settings, now.hour)
    if hourly_limits is not None:
        down, up = hourly_limits
        reasons.append("hourly_schedule")
    else:
        down = int(settings["weekend_down"] if weekend else settings["weekday_down"])
        up = int(settings["weekend_up"] if weekend else settings["weekday_up"])
    cpu = None
    if settings["load_protection_enabled"] or settings["auto_pause_cpu_enabled"]:
        # The load that matters is the one of the computer on which rTorrent runs.
        try:
            usage = rtorrent.remote_system_usage(profile) if profile.get("is_remote") else rtorrent.local_system_usage()
        except Exception as exc:
            LOGGER.warning("Planner of profile %s does not know the CPU load: %s", profile.get("id"), exc)
            usage = {}
        sampled_cpu = usage.get("cpu") if isinstance(usage, dict) else None
        if sampled_cpu is not None:
            cpu = float(sampled_cpu)
    if settings["load_protection_enabled"] and cpu is not None:
        if cpu >= float(settings["load_cpu_percent"]):
            pause_downloads = True
            reasons.append("high_load")
    if settings["auto_pause_cpu_enabled"]:
        pid = int(profile.get("id") or 0)
        if cpu is not None and cpu >= float(settings["auto_pause_cpu_percent"]):
            _HIGH_CPU_SINCE.setdefault(pid, time.monotonic())
            if time.monotonic() - _HIGH_CPU_SINCE[pid] >= 10:
                pause_downloads = True
                reasons.append("high_cpu")
        elif cpu is not None:
            _HIGH_CPU_SINCE.pop(pid, None)
    disk = None
    if settings["auto_pause_disk_enabled"]:
        disk = _disk_percent(profile, user_id, system_execution)
        if disk is not None and disk >= float(settings["auto_pause_disk_percent"]):
            pause_downloads = True
            reasons.append("high_disk")
    if settings["network_protection_enabled"]:
        nd = int(settings.get("network_max_down") or 0)
        nu = int(settings.get("network_max_up") or 0)
        if nd and (not down or down > nd):
            down = nd
            reasons.append("network_limit_down")
        if nu and (not up or up > nu):
            up = nu
            reasons.append("network_limit_up")
    if override_active:
        # The override suspends the whole plan, so the normal limits of the profile apply.
        pause_downloads = False
        down = up = 0
        reasons = ["manual_override"]
    plan_down, plan_up = down, up
    base = profile_speed_limits.get_limits(int(profile.get("id") or 0))
    # 0 in the plan means "no limit from the planner": the limit set for the profile stays in force.
    down, up = down or int(base["down"]), up or int(base["up"])
    return {
        "enabled": bool(settings["enabled"]),
        "profile_id": int(profile.get("id") or 0),
        "profile_name": _profile_label(settings),
        "dry_run": bool(settings.get("dry_run")),
        "manual_override_until": override_until if override_active else "",
        "matched_rule": reasons[0] if reasons else ("weekend" if weekend else "weekday"),
        "next_change_at": _next_boundary(now, settings),
        "pause_downloads": pause_downloads,
        "reasons": reasons,
        "down": down,
        "up": up,
        "plan_down": plan_down,
        "plan_up": plan_up,
        "weekend": weekend,
        "quiet": quiet,
        "in_night_window": in_night,
        "cpu": cpu,
        "disk": disk,
    }


def _applied_key(profile_id: int) -> str:
    return f"download_planner.applied_limits.{int(profile_id)}"


def planner_limited(profile_id: int) -> set[str]:
    """Return the directions whose current rTorrent limit was set by the planner."""
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (_applied_key(profile_id),)).fetchone()
    return set(filter(None, str((row or {}).get("value") or "").split(",")))


def _store_planner_limited(profile_id: int, directions: set[str]) -> None:
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (_applied_key(profile_id), ",".join(sorted(directions))))


def _apply_limits(profile: dict, plan_down: int, plan_up: int, *, force: bool = False) -> dict | None:
    """Apply planner limits, and give the profile limits back when the plan has none.

    A direction that the planner neither limits now nor limited before is left alone.
    """
    profile_id = int(profile["id"])
    base = profile_speed_limits.get_limits(profile_id)
    limited = planner_limited(profile_id)
    wanted: dict[str, int | None] = {}
    for direction, value in (("down", plan_down), ("up", plan_up)):
        if value:
            wanted[direction] = int(value)
        elif direction in limited or base["configured"]:
            wanted[direction] = int(base[direction])
        else:
            wanted[direction] = None
    now_limited = {direction for direction, value in (("down", plan_down), ("up", plan_up)) if value}
    key = (wanted["down"], wanted["up"])
    if key == (None, None) or (not force and _LAST_LIMITS.get(profile_id) == key):
        return None
    if now_limited - limited:
        # Stored first: if the application stops right now, the limit is still known to be ours.
        _store_planner_limited(profile_id, limited | now_limited)
    rtorrent.set_limits(profile, wanted["down"], wanted["up"])
    _store_planner_limited(profile_id, now_limited)
    _LAST_LIMITS[profile_id] = key
    return wanted


def _pause_downloads(profile: dict, hashes: list[str], reasons: list[str]) -> dict:
    """Pause torrents and remember exactly these, so only they are resumed later."""
    profile_id = int(profile["id"])
    # Written before the pause: a crash in between must not leave paused torrents nobody will resume.
    _remember_paused(profile_id, hashes, ",".join(reasons))
    action = rtorrent.action(profile, hashes, "pause", {"source": "download_planner", "reasons": reasons})
    not_paused = [str(item.get("hash")) for item in action.get("results") or [] if not item.get("ok", True) or item.get("skipped")]
    _clear_planned(profile_id, not_paused)
    return action


def _resume_planned(profile: dict) -> tuple[int, dict | None]:
    """Resume the torrents that the planner paused and that are still paused."""
    from .rtorrent import state as torrent_state

    profile_id = int(profile["id"])
    hashes = _planned_paused(profile_id)
    if not hashes:
        return 0, None
    # A torrent that the user has stopped or started in the meantime keeps the user's choice.
    results = torrent_state.start_many(
        rtorrent.client_for(profile), hashes,
        guard=lambda before: "" if before["paused"] or before["after_check"].startswith("paused") else "changed_by_user",
    )
    failed = [h for h, item in results.items() if not item["ok"] and item.get("skipped") != "missing_info_hash"]
    _clear_planned(profile_id, [h for h in hashes if h not in failed])
    resumed = sum(1 for item in results.values() if item["ok"] and not item.get("skipped"))
    return resumed, {"ok": not failed, "count": resumed, "failed": failed}


def _release(profile: dict, settings: dict) -> dict:
    """Undo what the planner did, after it was switched off."""
    profile_id = int(profile["id"])
    _PAUSE_REASONS.pop(profile_id, None)
    result: dict[str, Any] = {}
    if planner_limited(profile_id):
        result["limits"] = _apply_limits(profile, 0, 0, force=True)
    if _planned_paused(profile_id):
        if settings.get("auto_resume"):
            result["resumed"], _details = _resume_planned(profile)
        else:
            _clear_planned(profile_id)
    if result:
        _append_history(profile_id, "planner_disabled", {"resumed": result.get("resumed", 0)})
    return result


def enforce(profile: dict, force: bool = False, user_id: int | None = None, system_execution: bool = False) -> dict:
    """Apply planner decisions as an authorized user or trusted scheduler."""
    # Note: Manual checks retain RW enforcement while saved profile plans continue independently from user permissions.
    profile_id = int(profile.get("id") or 0)
    user_id = int(user_id or auth.current_user_id() or profile.get("user_id") or default_user_id())
    settings = get_settings(profile_id, user_id, system_execution)
    enabled = bool(settings.get("enabled"))

    def respond(**values: Any) -> dict:
        return {"ok": True, "enabled": enabled, "profile_id": profile_id, **values}

    if not system_execution and not auth.can_write_profile(profile_id, user_id):
        return {**respond(skipped=True, reason="execution user has no write access"), "enabled": False}
    startup_remaining = int(PLANNER_STARTUP_DELAY_SECONDS - (time.monotonic() - _APP_STARTED_AT))
    if not force and startup_remaining > 0:
        # Note: The background planner keeps the same startup grace as rTorrent config apply, while manual checks still run immediately.
        return respond(skipped=True, reason="startup_delay", retry_after_seconds=startup_remaining)
    dry_run = bool(settings.get("dry_run"))
    if not enabled or dry_run:
        # A plan that was switched off or changed to a dry run gives back everything it holds.
        _PAUSE_REASONS.pop(profile_id, None)
        if planner_limited(profile_id) or _planned_paused(profile_id):
            _release(profile, settings)
    if not enabled:
        if not force:
            return respond(skipped=True)
        return respond(history=history(profile_id, 20), history_total=history_count(profile_id), preview=preview(profile, user_id=user_id, system_execution=system_execution))
    now = time.monotonic()
    interval = int(settings.get("check_interval_seconds") or 30)
    if not force and profile_id in _LAST_RUN and now - _LAST_RUN[profile_id] < interval - 1:
        return respond(skipped=True)
    _LAST_RUN[profile_id] = now
    ready, connection_error = _rtorrent_ready(profile)
    if not ready:
        _log_connection_status(profile, "waiting", f"Download Planner is waiting for rTorrent: {connection_error}", error=connection_error, user_id=user_id, system_execution=system_execution)
        # The restarted rTorrent will not know our limits, so they are sent again.
        _LAST_LIMITS.pop(profile_id, None)
        return respond(skipped=True, reason="rtorrent_unavailable", error=connection_error, retry_after_seconds=interval)
    _log_connection_status(profile, "connected", "Download Planner detected a working rTorrent connection", user_id=user_id, system_execution=system_execution)

    decision = evaluate(profile, settings, user_id=user_id, system_execution=system_execution)
    reasons = list(decision["reasons"])
    result = {**decision, **respond(dry_run=dry_run, limits_changed=False, paused=0, resumed=0)}
    if dry_run:
        _record_dry_run(profile, decision, result, force)
    else:
        # The block comes first, so Smart Queue cannot start anything between the decision and the pause.
        if decision["pause_downloads"]:
            _PAUSE_REASONS[profile_id] = reasons
        limits = _apply_limits(profile, decision["plan_down"], decision["plan_up"], force=force)
        if limits:
            result["limits_changed"] = True
            _append_history(profile_id, "speed_limit_change", {"down": decision["down"], "up": decision["up"], "rule": decision["matched_rule"]})
        if decision["pause_downloads"]:
            _PAUSE_ENDED_AT.pop(profile_id, None)
            hashes = _active_downloading_hashes(profile)
            if hashes:
                action = _pause_downloads(profile, hashes, reasons)
                if "high_disk" in reasons and action.get("count"):
                    alerts.report(profile_id, "disk_full", [f"The disk is {decision.get('disk')}% full. {int(action['count'])} torrents were paused."])
                result["paused"] = int(action.get("count") or 0)
                result["pause_result"] = action
                _append_history(profile_id, "paused_torrents", {
                    "count": result["paused"], "rule": decision["matched_rule"], "reason": ", ".join(reasons),
                    "cpu": decision.get("cpu"), "disk": decision.get("disk"), "failed": int(action.get("failed_count") or 0),
                })
        else:
            _finish_pause(profile, settings, result)
    result["history"] = history(profile_id, 20)
    result["history_total"] = history_count(profile_id)
    result["preview"] = _preview_payload(profile_id, decision)
    return result


def _finish_pause(profile: dict, settings: dict, result: dict) -> None:
    """Resume torrents after the pause conditions are gone for the configured grace time."""
    profile_id = int(profile["id"])
    if not _planned_paused(profile_id):
        _PAUSE_REASONS[profile_id] = []
        return
    if not settings.get("auto_resume"):
        # They stay paused as a decision of the user; a later plan must not resume them by surprise.
        _clear_planned(profile_id)
        _PAUSE_REASONS[profile_id] = []
        return
    grace = int(settings.get("auto_resume_grace_seconds") or 0)
    ended = _PAUSE_ENDED_AT.setdefault(profile_id, time.monotonic())
    wait = int(grace - (time.monotonic() - ended))
    if wait > 0:
        _PAUSE_REASONS[profile_id] = ["resume_grace"]
        result["resume_wait_seconds"] = wait
        return
    _PAUSE_REASONS[profile_id] = []
    resumed, details = _resume_planned(profile)
    result["resumed"] = resumed
    result["resume_result"] = details
    if resumed:
        _append_history(profile_id, "resumed_torrents", {"resumed": resumed, "count": 0, "rule": result.get("matched_rule")})


def _record_dry_run(profile: dict, decision: dict, result: dict, force: bool) -> None:
    """Report what the plan would do. A row is written only when the decision changes."""
    profile_id = int(profile["id"])
    hashes = _active_downloading_hashes(profile) if decision["pause_downloads"] else []
    result["paused"] = len(hashes)
    key = (decision["down"], decision["up"], decision["pause_downloads"], decision["matched_rule"])
    if not force and _LAST_DRY_RUN.get(profile_id) == key:
        return
    _LAST_DRY_RUN[profile_id] = key
    _append_history(profile_id, "dry_run", {
        "down": decision["down"], "up": decision["up"], "count": len(hashes), "rule": decision["matched_rule"],
        "reason": ", ".join(decision["reasons"]) if decision["pause_downloads"] else "", "dry_run": True,
    })


def _preview_payload(profile_id: int, decision: dict) -> dict:
    return {
        "profile_id": profile_id,
        **{key: decision.get(key) for key in ("profile_name", "matched_rule", "next_change_at", "pause_downloads", "down", "up", "plan_down", "plan_up")},
        "reasons": decision.get("reasons", []),
        "manual_override_until": decision.get("manual_override_until", ""),
        "dry_run": decision.get("dry_run", False),
    }


def preview(profile: dict, user_id: int | None = None, system_execution: bool = False) -> dict:
    """Return the current planner decision without mutating rTorrent."""
    profile_id = int(profile.get("id") or 0)
    user_id = int(user_id or auth.current_user_id() or profile.get("user_id") or default_user_id())
    settings = get_settings(profile_id, user_id, system_execution)
    return _preview_payload(profile_id, evaluate(profile, settings, user_id=user_id, system_execution=system_execution))


def start_scheduler(socketio=None) -> None:
    """Start the browser-independent planner loop for every configured profile."""
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return
        _SCHEDULER_STARTED = True

    def start(target, *args) -> None:
        if socketio:
            socketio.start_background_task(target, *args)
        else:
            threading.Thread(target=target, args=args, daemon=True, name="pytorrent-download-planner").start()

    def run_profile(profile: dict, lock) -> None:
        from .websocket import emit_profile_event
        profile_id = int(profile["id"])
        try:
            # Note: The profile owner labels audit records only; saved planner state authorizes background execution.
            result = enforce(profile, force=False, user_id=_audit_user_id(profile), system_execution=True)
            if socketio and result.get("enabled") and not result.get("skipped"):
                emit_profile_event(socketio, "download_plan_update", result, profile_id)
        except Exception as exc:
            if not rtorrent.is_rtorrent_unavailable_error(exc):
                LOGGER.warning("Planner of profile %s failed", profile_id, exc_info=True)
            if socketio:
                emit_profile_event(socketio, "download_plan_update", {"ok": False, "profile_id": profile_id, "error": str(exc)}, profile_id)
        finally:
            lock.release()

    def loop() -> None:
        while True:
            try:
                for profile in _all_profiles():
                    # Every profile has its own thread, so one rTorrent that does not answer cannot delay the others.
                    lock = _profile_lock(int(profile["id"]))
                    if not lock.acquire(blocking=False):
                        continue
                    try:
                        start(run_profile, profile, lock)
                    except Exception:
                        lock.release()
                        raise
            except Exception:
                LOGGER.exception("Planner pass failed")
            if socketio:
                socketio.sleep(10)
            else:
                time.sleep(10)

    start(loop)
