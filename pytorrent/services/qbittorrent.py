"""The view of pyTorrent that programs made for qBittorrent (Sonarr, Radarr and others) see.

The torrent list comes from the cache, so these programs get an answer while
rTorrent is slow. Changes go through the job queue, so they survive a rTorrent
that does not answer. What rTorrent cannot hold (categories with a path, share
limits, additions that wait in the queue) is kept in the qbt_* tables.
"""
from __future__ import annotations

import base64
import binascii
import logging
import posixpath
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from xmlrpc.client import Fault

from ..config import SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL
from ..db import connect, utcnow
from . import rtorrent, smart_queue
from .rtorrent.client import POST_CHECK_DOWNLOAD_LABEL
from .rtorrent.state import label_category, label_names
from .torrent_cache import torrent_cache
from .workers import enqueue

LOGGER = logging.getLogger(__name__)

# qBittorrent 4.6 is understood by old and new versions of Sonarr and Radarr alike.
APP_VERSION = "v4.6.7"
API_VERSION = "2.9.3"
NO_ETA = 8640000
USE_GLOBAL = -2
MAX_LIST_AGE_SECONDS = 15 * 60
LIMIT_CHECK_SECONDS = 60
SETTINGS_TTL_SECONDS = 300
FORCE_START = "force start"
_SYSTEM_LABELS = {SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL, POST_CHECK_DOWNLOAD_LABEL}
_settings: dict[int, tuple[float, dict]] = {}


class ListUnavailable(RuntimeError):
    """The torrent list is not known. An empty list would look like removed downloads."""


# --- Torrent list ---

def cached_rows(profile: dict) -> dict[str, dict]:
    """Return the torrents by hash. A slow rTorrent delays the answer only for a moment."""
    profile_id = int(profile["id"])
    if torrent_cache.is_stale(profile_id, 10):
        age = torrent_cache.age_seconds(profile_id)
        # Right after a start the poller is already reading the list, and that answer is worth waiting for.
        usable = age is not None and age <= MAX_LIST_AGE_SECONDS
        worker = threading.Thread(target=torrent_cache.refresh_if_stale, args=(dict(profile), 10, not usable), daemon=True)
        worker.start()
        worker.join(4 if age is not None else 30)
    age = torrent_cache.age_seconds(profile_id)
    if age is None or age > MAX_LIST_AGE_SECONDS:
        raise ListUnavailable(torrent_cache.error(profile_id) or "rTorrent has not sent the torrent list yet")
    return {str(row["hash"]).upper(): row for row in torrent_cache.snapshot(profile_id)}


def _stored(profile_id: int) -> dict[str, dict]:
    with connect() as conn:
        return {row["torrent_hash"]: row for row in conn.execute(
            "SELECT q.*, j.status AS job_status, j.finished_at AS job_finished_at FROM qbt_torrents q LEFT JOIN jobs j ON j.id=q.job_id WHERE q.profile_id=?",
            (profile_id,),
        ).fetchall()}


def _is_waiting(row: dict) -> bool:
    """Return True for an addition that rTorrent has not shown yet."""
    status = row.get("job_status")
    if status in {"pending", "running"}:
        return True
    if status in {"done", "failed"}:
        try:
            finished = datetime.fromisoformat(str(row.get("job_finished_at"))).timestamp()
        except ValueError:
            return False
        # rTorrent loads in the background. A failed addition stays visible for a day, so it is noticed.
        return time.time() - finished < (60 if status == "done" else 86400)
    return False


def _moving(profile_id: int) -> set[str]:
    import json
    with connect() as conn:
        rows = conn.execute("SELECT payload_json FROM jobs WHERE profile_id=? AND status IN ('pending','running') AND action IN ('move','profile_transfer')", (profile_id,)).fetchall()
    return {str(h).upper() for row in rows for h in (json.loads(row["payload_json"] or "{}").get("hashes") or [])}


def _ratio_rule_done(profile_id: int) -> set[str]:
    with connect() as conn:
        return {row["torrent_hash"] for row in conn.execute("SELECT torrent_hash FROM ratio_assignments WHERE profile_id=? AND last_status='applied'", (profile_id,)).fetchall()}


def is_metadata(row: dict) -> bool:
    return str(row.get("name") or "").upper() == f"{str(row.get('hash') or '').upper()}.META"


def torrent_state(row: dict, *, moving: bool = False, forced: bool = False) -> str:
    """Translate a torrent row into the state names of qBittorrent 4."""
    complete, stopped = bool(row.get("complete")), not (row.get("state") and row.get("active"))
    if row.get("hashing"):
        return "checkingUP" if complete else "checkingDL"
    if row.get("status") == "Error":
        return "error"
    if moving:
        return "moving"
    if row.get("missing_data"):
        return "missingFiles"
    if is_metadata(row):
        return "pausedDL" if stopped else "metaDL"
    if complete:
        if stopped:
            return "pausedUP"
        return "forcedUP" if forced else "uploading" if row.get("up_rate") else "stalledUP"
    if stopped:
        labels = label_names(row.get("label"))
        if SMART_QUEUE_STALLED_LABEL in labels:
            return "stalledDL"
        return "queuedDL" if row.get("queued") else "pausedDL"
    return "forcedDL" if forced else "downloading" if row.get("down_rate") else "stalledDL"


def _torrent_item(row: dict, stored: dict, *, known: set[str], moving: bool, forced: bool, rule_done: bool) -> dict:
    now = int(time.time())
    complete, meta = bool(row.get("complete")), is_metadata(row)
    if meta:
        complete = False
    size, done = (0, 0) if meta else (int(row.get("size") or 0), int(row.get("completed_bytes") or 0))
    state = torrent_state(row, moving=moving, forced=forced)
    labels = [label for label in label_names(row.get("label")) if label not in _SYSTEM_LABELS]
    category = label_category(labels, known)
    save_path = str(row.get("path") or "").rstrip("/") or "/"
    ratio_limit = stored.get("ratio_limit", USE_GLOBAL)
    if rule_done and ratio_limit == USE_GLOBAL and state == "pausedUP":
        # A ratio group stopped it, which is what the global limit does in qBittorrent.
        ratio_limit = 0
    finished = int(row.get("completed_at") or 0) or int(stored.get("seeding_since") or 0)
    added = int(stored.get("added_at") or 0) or int(row.get("created") or 0)
    info_hash = str(row["hash"]).lower()
    return {
        "added_on": added,
        "amount_left": max(0, size - done) if not complete else 0,
        "auto_tmm": False,
        "availability": -1,
        "category": category,
        "completed": done,
        "completion_on": finished if complete else -1,
        "content_path": posixpath.join(save_path, str(row.get("file_name") or row.get("name") or "")),
        "dl_limit": 0,
        "dlspeed": int(row.get("down_rate") or 0),
        "download_path": "",
        "downloaded": int(row.get("down_total") or 0),
        "downloaded_session": int(row.get("down_total") or 0),
        "eta": int(row.get("eta_seconds") or 0) or NO_ETA,
        "f_l_piece_prio": False,
        "force_start": forced,
        "hash": info_hash,
        "inactive_seeding_time_limit": int(stored.get("inactive_seeding_time_limit", USE_GLOBAL)),
        "infohash_v1": info_hash,
        "infohash_v2": "",
        "last_activity": int(row.get("last_activity") or 0) or added,
        "magnet_uri": f"magnet:?xt=urn:btih:{info_hash}",
        "max_ratio": -1,
        "max_seeding_time": -1,
        "name": (stored.get("name") if meta else "") or str(row.get("name") or ""),
        "num_complete": int(row.get("seeds") or 0),
        "num_incomplete": max(0, int(row.get("peers") or 0) - int(row.get("seeds") or 0)),
        "num_leechs": max(0, int(row.get("peers") or 0) - int(row.get("seeds") or 0)),
        "num_seeds": int(row.get("seeds") or 0),
        "priority": 0 if complete else 4 - min(3, max(1, int(row.get("priority") or 2))),
        # Rounding must never show an unfinished torrent as finished.
        "progress": 1 if complete else min(0.9999, done / size) if size else 0,
        "ratio": float(row.get("ratio") or 0),
        "ratio_limit": ratio_limit,
        "save_path": save_path,
        "seeding_time": max(0, now - finished) if complete and finished else 0,
        "seeding_time_limit": int(stored.get("seeding_time_limit", USE_GLOBAL)),
        "seen_complete": 0,
        "seq_dl": False,
        "size": size,
        "state": state,
        "super_seeding": False,
        "tags": ", ".join(label for label in labels if label != category),
        "time_active": max(0, now - added) if added else 0,
        "total_size": size,
        "tracker": "",
        "up_limit": 0,
        "uploaded": int(row.get("up_total") or 0),
        "uploaded_session": int(row.get("up_total") or 0),
        "upspeed": int(row.get("up_rate") or 0),
    }


def _waiting_item(stored: dict) -> dict:
    row = {"hash": stored["torrent_hash"], "name": stored["name"], "size": stored["size"], "path": stored["save_path"], "label": stored["category"]}
    item = _torrent_item(row, stored, known=set(), moving=False, forced=False, rule_done=False)
    failed = stored.get("job_status") == "failed"
    return {**item, "state": "error" if failed else "metaDL" if stored["is_magnet"] else "queuedDL"}


def torrents(profile: dict, hashes: set[str] | None = None) -> list[dict]:
    """Return all torrents, or only the given upper case hashes."""
    profile_id = int(profile["id"])
    stored = _stored(profile_id)
    waiting = {h: row for h, row in stored.items() if row.get("job_id") and _is_waiting(row)}
    try:
        rows = cached_rows(profile) if hashes is None or not hashes <= set(waiting) else {}
    except ListUnavailable:
        if hashes is None or not hashes & set(waiting):
            raise
        rows = {}
    known = set(categories(profile_id))
    moving, rule_done = _moving(profile_id), _ratio_rule_done(profile_id)
    forced = {row["torrent_hash"] for row in smart_queue.list_exclusions(profile_id) if row.get("reason") == FORCE_START}
    result = [
        _torrent_item(row, stored.get(h, {}), known=known, moving=h in moving, forced=h in forced, rule_done=h in rule_done)
        for h, row in rows.items() if hashes is None or h in hashes
    ]
    result += [_waiting_item(row) for h, row in waiting.items() if h not in rows and (hashes is None or h in hashes)]
    return result


# --- Settings of rTorrent ---

def settings(profile: dict) -> dict:
    """Return the values that clients ask for every minute. rTorrent is asked rarely, and old values survive a pause."""
    profile_id = int(profile["id"])
    cached = _settings.get(profile_id)
    if cached and time.monotonic() - cached[0] < SETTINGS_TTL_SECONDS:
        return cached[1]
    try:
        dht, path = rtorrent.client_for(profile).multicall([("dht.statistics", ""), ("directory.default",)])
        if isinstance(path, Fault) or not str(path or "").strip():
            path = rtorrent.default_download_path(profile)
        value = {"path": str(path).rstrip("/") or "/", "dht": not isinstance(dht, dict) or str(dht.get("dht") or "") not in {"disable", "off"}}
    except Exception:
        if cached:
            return cached[1]
        raise
    _settings[profile_id] = (time.monotonic(), value)
    return value


def default_save_path(profile: dict) -> str:
    from . import preferences
    custom = str((preferences.get_preferences(profile_id=int(profile["id"])) or {}).get("default_download_path") or "").strip()
    return custom.rstrip("/") or settings(profile)["path"]


# --- Categories and tags ---

def categories(profile_id: int) -> dict[str, dict]:
    with connect() as conn:
        labels = [row["name"] for row in conn.execute("SELECT name FROM labels WHERE profile_id=? ORDER BY name", (profile_id,)).fetchall()]
        own = conn.execute("SELECT name,save_path FROM qbt_categories WHERE profile_id=? ORDER BY name", (profile_id,)).fetchall()
    result = {name: {"name": name, "savePath": ""} for name in labels if name not in _SYSTEM_LABELS}
    result.update({row["name"]: {"name": row["name"], "savePath": row["save_path"]} for row in own})
    return result


def valid_label(name: str) -> str:
    name = str(name or "").strip()
    if not name or name in _SYSTEM_LABELS or label_names(name) != [name] or any(ord(char) < 32 for char in name):
        raise ValueError("The name is empty or contains characters that a label cannot hold (, ; |)")
    return name


def save_category(profile_id: int, name: str, save_path: str | None, user_id: int) -> None:
    name, now = valid_label(name), utcnow()
    with connect() as conn:
        if save_path is None:
            conn.execute("INSERT OR IGNORE INTO qbt_categories(profile_id,name) VALUES(?,?)", (profile_id, name))
        else:
            conn.execute("INSERT INTO qbt_categories(profile_id,name,save_path) VALUES(?,?,?) ON CONFLICT(profile_id,name) DO UPDATE SET save_path=excluded.save_path", (profile_id, name, str(save_path).strip()))
        add_label(conn, profile_id, name, user_id, now)


def add_label(conn, profile_id: int, name: str, user_id: int, now: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO labels(created_by_user_id,updated_by_user_id,profile_id,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
        (user_id, user_id, profile_id, name, now, now),
    )


def remove_categories(profile_id: int, names: list[str]) -> None:
    with connect() as conn:
        for name in names:
            conn.execute("DELETE FROM qbt_categories WHERE profile_id=? AND name=?", (profile_id, name))
            conn.execute("DELETE FROM labels WHERE profile_id=? AND name=?", (profile_id, name))


def category_path(profile: dict, category: str) -> str:
    """Return the directory for new torrents of a category; a relative one is below the default directory."""
    path = str(categories(int(profile["id"])).get(category, {}).get("savePath") or "").strip()
    if path.startswith("/"):
        return path
    base = default_save_path(profile)
    return posixpath.join(base, path) if path else base


# --- Additions ---

def magnet_info(uri: str) -> tuple[str, str]:
    """Return the (hash, name) of a magnet link; the hash is empty for links without a v1 hash."""
    query = parse_qs(urlsplit(uri).query)
    name = (query.get("dn") or [""])[0]
    for value in query.get("xt") or []:
        prefix, _sep, digest = value.rpartition(":")
        if prefix.lower() != "urn:btih":
            continue
        if len(digest) == 40 and all(char in "0123456789abcdefABCDEF" for char in digest):
            return digest.upper(), name
        if len(digest) == 32:
            try:
                return base64.b32decode(digest.upper()).hex().upper(), name
            except binascii.Error:
                continue
    return "", name


def remember_addition(profile_id: int, info_hash: str, *, name: str, category: str, save_path: str, size: int, magnet: bool, job_id: str | None, limits: dict) -> None:
    values = {
        "name": name, "category": category, "save_path": save_path, "size": int(size), "is_magnet": int(magnet), "job_id": job_id,
        "ratio_limit": limits.get("ratio_limit", USE_GLOBAL), "seeding_time_limit": limits.get("seeding_time_limit", USE_GLOBAL),
        "inactive_seeding_time_limit": limits.get("inactive_seeding_time_limit", USE_GLOBAL),
        "added_at": int(time.time()), "seeding_since": 0, "limit_job_id": None, "missing_since": 0,
    }
    with connect() as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO qbt_torrents(profile_id,torrent_hash,{','.join(values)}) VALUES(?,?,{','.join('?' * len(values))})",
            (profile_id, info_hash, *values.values()),
        )


def set_limits(profile_id: int, hashes: list[str], limits: dict) -> None:
    """Save share limits. The torrent is checked against them again, even if it was stopped before."""
    with connect() as conn:
        for h in hashes:
            conn.execute("INSERT OR IGNORE INTO qbt_torrents(profile_id,torrent_hash,added_at) VALUES(?,?,0)", (profile_id, h))
            conn.execute(
                "UPDATE qbt_torrents SET ratio_limit=?,seeding_time_limit=?,inactive_seeding_time_limit=?,limit_job_id=NULL WHERE profile_id=? AND torrent_hash=?",
                (limits.get("ratio_limit", USE_GLOBAL), limits.get("seeding_time_limit", USE_GLOBAL), limits.get("inactive_seeding_time_limit", USE_GLOBAL), profile_id, h),
            )


def end_additions(profile_id: int, hashes: list[str]) -> None:
    """Stop showing torrents as being added, because they are removed now."""
    with connect() as conn:
        conn.executemany("UPDATE qbt_torrents SET job_id=NULL WHERE profile_id=? AND torrent_hash=?", [(profile_id, h) for h in hashes])


def forget(profile_id: int, hashes: list[str]) -> None:
    with connect() as conn:
        conn.executemany("DELETE FROM qbt_torrents WHERE profile_id=? AND torrent_hash=?", [(profile_id, h) for h in hashes])


def job_status(job_id: str | None) -> str:
    with connect() as conn:
        row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id or "",)).fetchone()
    return str((row or {}).get("status") or "")


def wait_for_job(job_id: str | None, timeout: float) -> str:
    """Wait a moment for a job, so a client that reads right after its change sees the change."""
    deadline = time.monotonic() + timeout
    while True:
        status = job_status(job_id)
        if status not in {"pending", "running"} or time.monotonic() >= deadline:
            return status
        time.sleep(0.05)


def waiting_jobs(profile_id: int, hashes: list[str]) -> dict[str, str]:
    """Return the unfinished add jobs of these torrents."""
    stored = _stored(profile_id)
    return {h: stored[h]["job_id"] for h in hashes if stored.get(h, {}).get("job_status") in {"pending", "running"}}


# --- Share limits ---

def limit_reached(row: dict, stored: dict, now: float | None = None) -> str:
    """Return the reason why seeding should end, or an empty string."""
    now = time.time() if now is None else now
    if not row.get("complete") or is_metadata(row):
        return ""
    if stored["ratio_limit"] >= 0 and float(row.get("ratio") or 0) >= float(stored["ratio_limit"]):
        return f"ratio {float(row.get('ratio') or 0):.2f} reached the limit {float(stored['ratio_limit']):.2f}"
    since = int(row.get("completed_at") or 0) or int(stored.get("seeding_since") or 0)
    if stored["seeding_time_limit"] >= 0 and since and now - since >= stored["seeding_time_limit"] * 60:
        return f"seeding time reached the limit of {stored['seeding_time_limit']} min"
    active = max(int(row.get("last_activity") or 0), since)
    if stored["inactive_seeding_time_limit"] >= 0 and active and now - active > stored["inactive_seeding_time_limit"] * 60:
        return f"no transfer for {stored['inactive_seeding_time_limit']} min"
    return ""


def check_limits(profile: dict) -> list[str]:
    """Stop finished torrents that reached the limit set by Sonarr, Radarr or another client."""
    profile_id, now = int(profile["id"]), int(time.time())
    result = torrent_cache.refresh_if_stale(profile, 2 * LIMIT_CHECK_SECONDS)
    age = torrent_cache.age_seconds(profile_id)
    if not result.get("ok") or age is None or age > 4 * LIMIT_CHECK_SECONDS:
        return []
    rows = {str(row["hash"]).upper(): row for row in torrent_cache.snapshot(profile_id)}
    stopped = []
    for h, stored in _stored(profile_id).items():
        row = rows.get(h)
        changes: dict = {}
        if row is None:
            if _is_waiting(stored):
                continue
            if not stored["missing_since"]:
                changes["missing_since"] = now
            elif now - stored["missing_since"] > 86400:
                # rTorrent may load its session for a long time, so a torrent is forgotten only after a day.
                forget(profile_id, [h])
                continue
        else:
            if stored["missing_since"]:
                changes["missing_since"] = 0
            if row.get("complete") and not row.get("completed_at") and not stored["seeding_since"] and not is_metadata(row):
                changes["seeding_since"] = now
            reason = limit_reached(row, {**stored, **changes}, now)
            # A torrent that a person starts again after the limit stays started.
            handled = stored["limit_job_id"] and job_status(stored["limit_job_id"]) != "failed"
            if reason and row.get("state") and not row.get("hashing") and not handled:
                changes["limit_job_id"] = enqueue("stop", profile_id, {
                    "hashes": [str(row["hash"])], "source": "share limit",
                    "job_context": {"source": "share limit", "hash_count": 1, "reason": reason, "items": [{"hash": str(row["hash"]), "name": row.get("name") or ""}]},
                }, user_id=int(profile.get("user_id") or 0) or None, system_managed=True)
                stopped.append(h)
        if changes:
            with connect() as conn:
                conn.execute(f"UPDATE qbt_torrents SET {','.join(f'{key}=?' for key in changes)} WHERE profile_id=? AND torrent_hash=?", (*changes.values(), profile_id, h))
    return stopped


_scheduler_started = False


def start_scheduler(socketio=None) -> None:
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop() -> None:
        from .preferences import get_profile_for_system
        while True:
            time.sleep(LIMIT_CHECK_SECONDS)
            try:
                with connect() as conn:
                    ids = [row["profile_id"] for row in conn.execute("SELECT DISTINCT profile_id FROM qbt_torrents").fetchall()]
                for profile_id in ids:
                    try:
                        profile = get_profile_for_system(profile_id)
                        if profile:
                            check_limits(profile)
                    except Exception as exc:
                        LOGGER.warning("Share limits of profile %s were not checked: %s", profile_id, exc)
            except Exception:
                LOGGER.exception("Share limit check failed")

    if socketio:
        socketio.start_background_task(loop)
    else:
        threading.Thread(target=loop, daemon=True, name="pytorrent-share-limits").start()
