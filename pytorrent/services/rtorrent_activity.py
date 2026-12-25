"""Finds out what rTorrent is doing while it does not answer.

rTorrent answers nothing while it loads its session, saves it, or waits for a disk. A question over
SCGI would only wait as well, so everything here comes from what pyTorrent already knows and, when
rTorrent runs on this machine, from its process and session directory.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time

from ..db import connect
from . import alerts, operation_logs, rtorrent
from .torrent_cache import torrent_cache

LOGGER = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 2.0
# Shorter silences are normal: rTorrent answers one call at a time.
SILENCE_SECONDS = 4.0
HUNG_AFTER_SECONDS = 300.0
FACTS_INTERVAL_SECONDS = 300.0
SESSION_SAMPLE = 200
SESSION_SAMPLE_SECONDS = 5.0
LOG_OUTAGE_SECONDS = 60.0
ALERT_OUTAGE_SECONDS = 180.0
_FACTS_KEY = "rtorrent_facts:"
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

_started = False
_start_lock = threading.Lock()
_lock = threading.Lock()
_current: dict[int, dict] = {}
_outages: dict[int, dict] = {}
_facts: dict[int, dict] = {}
_facts_due: dict[int, float] = {}
_facts_running: set[int] = set()


# --- What is known from the time rTorrent still answered ---------------------

def _load_facts(profile_id: int, url: str) -> dict:
    facts = _facts.get(profile_id)
    if facts is None:
        with connect() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key=?", (f"{_FACTS_KEY}{profile_id}",)).fetchone()
        try:
            facts = json.loads(row["value"]) if row else {}
        except (TypeError, ValueError):
            facts = {}
        _facts[profile_id] = facts
    return facts if facts.get("url") == url else {}


def _remember(profile: dict, outage: dict | None = None) -> None:
    """Store where the process and the session of a working rTorrent are, for the time it does not answer."""
    profile_id, url = int(profile["id"]), str(profile.get("scgi_url") or "")
    try:
        client = rtorrent.client_for(profile)
        pid, session = int(client.call("system.pid") or 0), str(client.call("session.path") or "")
        old = _load_facts(profile_id, url)
        facts = {"url": url, "pid": pid, "session": session, "start_seconds": old.get("start_seconds")}
        facts["visible"] = _is_local(url) and _is_rtorrent(pid)
        started = _process_started(pid) if facts["visible"] else None
        # The outage was a start only when this process had not answered before it.
        answered = outage["answered_before"] if outage else 0
        if outage and started and answered < started and (answered or outage["since"] - started < 600):
            facts["start_seconds"] = round(outage["until"] - started)
        if facts != old:
            with connect() as conn:
                conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (f"{_FACTS_KEY}{profile_id}", json.dumps(facts)))
            _facts[profile_id] = facts
    except Exception as exc:
        LOGGER.debug("Facts about rTorrent of profile %s could not be read: %s", profile_id, exc)
    finally:
        with _lock:
            _facts_running.discard(profile_id)


def _schedule_facts(profile: dict, outage: dict | None = None) -> None:
    profile_id = int(profile["id"])
    now = time.monotonic()
    with _lock:
        if profile_id in _facts_running or (outage is None and now < _facts_due.get(profile_id, 0.0)):
            return
        _facts_due[profile_id] = now + FACTS_INTERVAL_SECONDS
        _facts_running.add(profile_id)
    threading.Thread(target=_remember, args=(dict(profile), outage), name="pytorrent-rtorrent-facts", daemon=True).start()


# --- The process and its session on this machine -----------------------------

def _is_local(url: str) -> bool:
    try:
        host, port, _path = rtorrent.parse_scgi_url(url)
    except ValueError:
        return False
    if not port or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _is_rtorrent(pid: int) -> bool:
    return pid > 0 and _read(f"/proc/{pid}/comm").startswith("rtorrent")


def _process_stat(pid: int) -> list[str]:
    # The name in brackets may contain spaces, the fields after it do not.
    return _read(f"/proc/{pid}/stat").rpartition(")")[2].split()


def _process_started(pid: int) -> float | None:
    """Return the start time of a process as an epoch time."""
    stat, uptime = _process_stat(pid), _read("/proc/uptime").split()
    if len(stat) < 20 or not uptime:
        return None
    return time.time() - max(0.0, float(uptime[0]) - int(stat[19]) / _CLOCK_TICKS)


def _find_process(facts: dict) -> int:
    """Return the process of this rTorrent; 0 when it is unknown."""
    owner = _read(os.path.join(facts["session"], "rtorrent.lock")).rpartition("+")[2].strip() if facts.get("session") else ""
    for pid in (int(owner) if owner.isdigit() else 0, int(facts.get("pid") or 0)):
        if _is_rtorrent(pid):
            return pid
    if facts:
        return 0
    try:
        found = [int(name) for name in os.listdir("/proc") if name.isdigit() and _is_rtorrent(int(name))]
    except OSError:
        return 0
    return found[0] if len(found) == 1 else 0


def _process_load(pid: int, outage: dict) -> tuple[str, float]:
    """Return the main thread state and the share of one CPU used since the previous look."""
    states = []
    for _ in range(5):
        stat = _process_stat(pid)
        if len(stat) < 13:
            return "", 0.0
        states.append(stat[0])
        time.sleep(0.02)
    used, now = (int(stat[11]) + int(stat[12])) / _CLOCK_TICKS, time.monotonic()
    old_used, old_now = outage.get("cpu") or (used, now)
    outage["cpu"] = (used, now)
    share = (used - old_used) / (now - old_now) if now > old_now else 0.0
    state = next((item for item in ("T", "t", "Z", "D", "R") if item in states), "S")
    return state, max(0.0, share)


def _session_progress(session: str, outage: dict) -> dict:
    """Tell from file times whether the session is being saved and how much of it is done."""
    seen = outage.get("session")
    now = time.monotonic()
    if seen and now < seen["due"]:
        return seen
    if not seen:
        try:
            names = sorted(name for name in os.listdir(session) if name.endswith(".torrent"))
        except OSError:
            names = []
        # Looking at every file would add to the load of a busy disk.
        seen = outage["session"] = {"total": len(names), "sample": names[::max(1, len(names) // SESSION_SAMPLE)]}
    newest, saved = 0.0, 0
    for name in ["", *(f"{name}.rtorrent" for name in seen["sample"])]:
        try:
            changed = os.stat(os.path.join(session, name)).st_mtime
        except OSError:
            continue
        newest = max(newest, changed)
        if name and changed >= outage["since"] - 5:
            saved += 1
    seen["writing"] = time.time() - newest < 15
    seen["share"] = saved / len(seen["sample"]) if seen["sample"] else 0.0
    seen["due"] = now + SESSION_SAMPLE_SECONDS
    return seen


# --- The answer for the browser ----------------------------------------------

def _jobs(profile_id: int) -> tuple[list[dict], int]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT action, progress_total FROM jobs WHERE profile_id=? AND status IN ('pending','running') ORDER BY rowid LIMIT 3", (profile_id,)
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE profile_id=? AND status IN ('pending','running')", (profile_id,)).fetchone()["n"]
    return [{"action": str(row["action"]), "count": int(row["progress_total"] or 0)} for row in rows], int(total)


def _progress(share: float, elapsed: float, total: int = 0, *, estimated: bool = False) -> dict:
    share = min(0.99, max(0.0, share))
    left = elapsed / share - elapsed if share >= 0.02 else None
    return {
        "percent": round(share * 100), "done": round(share * total), "total": total, "estimated": estimated,
        "seconds_left": None if left is None else round(left),
    }


def _phase(profile: dict, health: dict, outage: dict) -> dict:
    """Return phase, title, detail and optional progress for one rTorrent that does not answer."""
    profile_id, url = int(profile["id"]), str(profile.get("scgi_url") or "")
    now = time.time()
    silent = now - outage["since"]
    error = str(health.get("last_error") or "").lower() if health.get("consecutive_failures") else ""
    refused = "refused" in error or "no such file" in error
    local = _is_local(url) and os.path.isdir("/proc/self") and not profile.get("is_remote")
    facts = _load_facts(profile_id, url) if local else {}
    pid = _find_process(facts) if local else 0

    # A process seen here before and gone now has ended, also when no new connection was tried yet.
    if local and not pid and (refused or facts.get("visible")):
        return {"phase": "not_running", "title": "rTorrent is not running", "detail": "Nothing listens on its SCGI address. Start rTorrent; pyTorrent connects by itself."}
    started = _process_started(pid) if pid else None
    # A new process may not have opened its port yet, or the refusal is older than the process.
    new_process = bool(started) and pid != int(facts.get("pid") or 0) and float(health.get("last_success_at") or 0) < started
    if refused and not new_process:
        return {"phase": "refused", "title": "rTorrent refuses connections", "detail": "Nothing listens on the SCGI address. rTorrent is stopped, or its address has changed."}
    if any(text in error for text in ("unreachable", "no route", "name or service", "name resolution", "nodename")):
        return {"phase": "unreachable", "title": "The rTorrent machine cannot be reached", "detail": "The network connection or the host name does not work."}
    if not pid:
        return {"phase": "silent", "title": "rTorrent accepts connections but does not answer",
                "detail": "It may be loading or saving its session, or waiting for a disk. More can be told "
                          + ("after its first answer." if local else "only when it runs on the same machine as pyTorrent.")}

    state, cpu = _process_load(pid, outage)
    if state in {"T", "t"}:
        return {"phase": "suspended", "title": "The rTorrent process is suspended", "detail": f"Process {pid} was stopped by a signal and has to be continued (kill -CONT {pid})."}
    if state == "Z":
        return {"phase": "not_running", "title": "rTorrent has ended", "detail": "The process ended and waits to be cleaned up. Start rTorrent again."}

    session = _session_progress(facts["session"], outage) if facts.get("session") else {}
    total = int(session.get("total") or 0)
    work = "waits for the disk" if state == "D" else f"uses {round(cpu * 100)}% of a CPU core" if cpu >= 0.05 else ""
    # A process that is known from its answers has finished its start.
    if new_process:
        result = {"phase": "starting", "title": "rTorrent is starting", "detail": f"It loads {total} torrents from its session." if total else "It loads its session."}
        if facts.get("start_seconds"):
            result["progress"] = _progress((now - started) / float(facts["start_seconds"]), now - started, estimated=True)
            result["detail"] += " The estimate comes from the previous start."
        return {**result, "work": work, "process_started_at": started}
    if session.get("writing"):
        result = {"phase": "saving_session", "title": "rTorrent is saving its session",
                  "detail": "It writes the state of all torrents to disk and answers nothing until it is done."}
        if session["share"] > 0:
            result["progress"] = _progress(session["share"], silent, total)
        return {**result, "work": work}
    checking = sum(1 for row in torrent_cache.snapshot(profile_id) if row.get("status") == "Checking")
    if state == "D":
        return {"phase": "disk", "title": "rTorrent is waiting for the disk", "detail": "A slow or overloaded disk blocks it.", "checking": checking}
    if cpu >= 0.5:
        return {"phase": "cpu", "title": "rTorrent is busy", "detail": f"It works on something long and {work}.", "checking": checking}
    if silent >= HUNG_AFTER_SECONDS:
        return {"phase": "hung", "title": "rTorrent seems to be hung", "detail": f"For {round(silent / 60)} minutes it has neither answered nor used the disk or the CPU. It probably has to be restarted (process {pid})."}
    return {"phase": "slow", "title": "rTorrent takes long to answer", "detail": f"The process is running{' and ' + work if work else ''}.", "checking": checking}


def describe(profile: dict, health: dict, outage: dict) -> dict:
    """Return everything the browser shows about an rTorrent that does not answer."""
    profile_id = int(profile["id"])
    jobs, job_count = _jobs(profile_id)
    return {
        "profile_id": profile_id, "answering": False,
        "silent_seconds": round(max(0.0, time.time() - outage["since"])),
        "last_answer_at": float(health.get("last_success_at") or 0) or None,
        "retry_in_seconds": health.get("retry_in_seconds") or 0,
        "list_age_seconds": torrent_cache.age_seconds(profile_id),
        "jobs": jobs, "job_count": job_count,
        **_phase(profile, health, outage),
    }


def current(profile_id: int) -> dict:
    """Return the last known state without any waiting."""
    return dict(_current.get(int(profile_id)) or {"profile_id": int(profile_id), "answering": True})


def _duration(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


def _log_outage(profile_id: int, outage: dict) -> None:
    seconds = outage["until"] - outage["since"]
    if seconds < LOG_OUTAGE_SECONDS:
        return
    title = max(outage["phases"], key=outage["phases"].get) if outage["phases"] else "reason unknown"
    operation_logs.record(
        profile_id, "rtorrent_outage", f"rTorrent did not answer for {_duration(seconds)}: {title}", severity="warning", source="system",
        action="rtorrent_outage", details={"seconds": round(seconds), "phases": outage["phases"]}, actor_type="system",
    )


def check(profile: dict) -> dict | None:
    """Look at one profile. Returns the state to send to the browsers, or None when all is well."""
    profile_id = int(profile["id"])
    health = rtorrent.endpoint_health(str(profile.get("scgi_url") or ""))
    outage = _outages.get(profile_id)
    if outage and outage["url"] != profile.get("scgi_url"):
        outage = _outages.pop(profile_id) and None
    silent = float(health.get("silent_seconds") or 0)
    if health.get("consecutive_failures") or silent >= SILENCE_SECONDS:
        if not outage:
            since = health.get("failing_since") or time.time() - silent
            outage = _outages[profile_id] = {"since": float(since), "url": profile.get("scgi_url"), "phases": {}, "answered_before": float(health.get("last_success_at") or 0)}
        state = _current[profile_id] = describe(profile, health, outage)
        outage["phases"][state["title"]] = outage["phases"].get(state["title"], 0) + 1
        if state["silent_seconds"] >= ALERT_OUTAGE_SECONDS and not outage.get("alerted"):
            outage["alerted"] = True
            alerts.report(profile_id, "rtorrent_down", [f"{state['title']}. {state['detail']}"])
        return state
    if outage:
        _outages.pop(profile_id, None)
        _current.pop(profile_id, None)
        outage["until"] = float(health.get("last_success_at") or time.time())
        _log_outage(profile_id, outage)
        if outage.get("alerted"):
            alerts.report(profile_id, "rtorrent_up", [f"It did not answer for {_duration(outage['until'] - outage['since'])}."])
        _schedule_facts(profile, outage)
        return {"profile_id": profile_id, "answering": True, "silent_seconds": round(outage["until"] - outage["since"])}
    if health.get("last_success_at"):
        _schedule_facts(profile)
    return None


def start(socketio) -> None:
    global _started
    with _start_lock:
        if _started:
            return
        _started = True

    def runner() -> None:
        profiles, due = [], 0.0
        while True:
            socketio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                if time.monotonic() >= due:
                    with connect() as conn:
                        profiles = [dict(row) for row in conn.execute("SELECT * FROM rtorrent_profiles ORDER BY id").fetchall()]
                    due = time.monotonic() + 15
            except Exception:
                LOGGER.exception("Profiles could not be read")
            for profile in profiles:
                try:
                    state = check(profile)
                    if state:
                        socketio.emit("rtorrent_activity", state, to=f"profile:{int(profile['id'])}")
                except Exception:
                    LOGGER.exception("The state of rTorrent of profile %s could not be determined", profile.get("id"))

    socketio.start_background_task(runner)
