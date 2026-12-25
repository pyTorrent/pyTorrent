from __future__ import annotations
import logging
import time
from .client import *
from urllib.parse import unquote
from .files import set_file_priorities
from .state import *
from .state import label_names as _label_names, label_value as _label_value, is_missing_torrent_error as _is_missing_info_hash_error

LOGGER = logging.getLogger(__name__)
XMLRPC_DEFAULT_SIZE_LIMIT_BYTES = 512 * 1024


def _unique_torrent_hashes(torrent_hashes: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for value in torrent_hashes or []:
        torrent_hash = str(value or "").strip()
        if not torrent_hash or torrent_hash in seen:
            continue
        seen.add(torrent_hash)
        unique.append(torrent_hash)
    return unique


def _missing_info_hash_item(torrent_hash: str, exc: Exception, context: dict | None = None) -> dict:
    """Return a consistent per-torrent skip record for stale or broken rTorrent hashes."""
    context = context or {}
    item = {
        "hash": torrent_hash,
        "ok": False,
        "error": str(exc),
        "skipped": "missing_info_hash",
        "skipped_reason": "rTorrent could not find this info-hash, so pyTorrent skipped it and continued the job.",
    }
    for key in ("name", "path", "size", "label"):
        value = context.get(key)
        if value not in (None, ""):
            item[key] = value
    return item


def _job_context_item(payload: dict | None, torrent_hash: str) -> dict:
    """Read optional job metadata captured when the user queued the action."""
    for item in ((payload or {}).get("job_context") or {}).get("items") or []:
        if str((item or {}).get("hash") or "") == str(torrent_hash):
            return dict(item or {})
    return {}


def _parse_xmlrpc_size_limit(value) -> int:
    """Parse rTorrent XML-RPC size values such as 524288, 16M or 8K."""
    text = str(value or '').strip().lower()
    if not text:
        return XMLRPC_DEFAULT_SIZE_LIMIT_BYTES
    multiplier = 1
    if text[-1:] in {'k', 'm', 'g'}:
        suffix = text[-1]
        text = text[:-1]
        multiplier = {'k': 1024, 'm': 1024 * 1024, 'g': 1024 * 1024 * 1024}[suffix]
    try:
        return max(1, int(float(text) * multiplier))
    except Exception:
        return XMLRPC_DEFAULT_SIZE_LIMIT_BYTES


def xmlrpc_size_limit(profile: dict, *, client: ScgiRtorrentClient | None = None) -> dict:
    """Return the current rTorrent XML-RPC request size limit."""
    # Note: Bulk operations may reuse an existing target client so limit discovery does not allocate another client wrapper.
    try:
        raw = (client or client_for(profile)).call('network.xmlrpc.size_limit')
        limit = _parse_xmlrpc_size_limit(raw)
        return {'ok': True, 'raw': str(raw), 'bytes': limit, 'human': human_size(limit)}
    except Exception as exc:
        return {'ok': False, 'raw': '', 'bytes': XMLRPC_DEFAULT_SIZE_LIMIT_BYTES, 'human': human_size(XMLRPC_DEFAULT_SIZE_LIMIT_BYTES), 'error': str(exc)}


def _load_commands(directory: str = "", label: str = "", *, directory_base: bool = False) -> list[str]:
    """Build the extra commands of load.*; values are quoted because rTorrent parses them as command text."""
    commands = []
    if directory:
        commands.append(f"{'d.directory_base.set' if directory_base else 'd.directory.set'}={rt_quote(directory)}")
    if label:
        commands.append(f"d.custom1.set={rt_quote(label)}")
    return commands


def estimate_torrent_upload_request_size(data: bytes, start: bool = True, directory: str = '', label: str = '', file_priorities: list[dict] | None = None, *, directory_base: bool = False) -> int:
    """Estimate the XML-RPC body size produced by rTorrent load.raw* for a .torrent file."""
    # Note: Multi-file profile transfers can use d.directory_base.set to preserve the exact existing data root without appending d.name again.
    commands = _load_commands(directory, label, directory_base=directory_base)
    method = 'load.raw' if file_priorities else ('load.raw_start' if start else 'load.raw')
    return len(dumps(("", Binary(data), *commands), methodname=method, allow_none=True).encode('utf-8'))


def validate_torrent_upload_size(profile: dict, data: bytes, start: bool = True, directory: str = '', label: str = '', file_priorities: list[dict] | None = None) -> dict:
    """Check whether a .torrent upload fits the active rTorrent XML-RPC size limit."""
    limit = xmlrpc_size_limit(profile)
    request_bytes = estimate_torrent_upload_request_size(data, start, directory, label, file_priorities)
    allowed = request_bytes <= int(limit.get('bytes') or XMLRPC_DEFAULT_SIZE_LIMIT_BYTES)
    return {
        'ok': allowed,
        'request_bytes': request_bytes,
        'request_h': human_size(request_bytes),
        'limit_bytes': int(limit.get('bytes') or XMLRPC_DEFAULT_SIZE_LIMIT_BYTES),
        'limit_h': limit.get('human') or human_size(XMLRPC_DEFAULT_SIZE_LIMIT_BYTES),
        'limit_raw': limit.get('raw') or '',
        'limit_read_ok': bool(limit.get('ok')),
        'limit_error': limit.get('error') or '',
        'setting': 'network.xmlrpc.size_limit',
        'suggested_value': '16M',
    }


_AFTER_CHECK_ATTEMPTS: dict[tuple[int, str], int] = {}
_AFTER_CHECK_MAX_ATTEMPTS = 3


def _apply_state_to_row(row: dict, state: dict) -> None:
    """Refresh a list row after a state change made during the same poll."""
    for key in ("state", "active", "open", "hashing", "complete", "label", "message", "status", "paused", "queued", "post_check", "after_check"):
        if key in state:
            row[key] = state[key]


def _cleanup_post_check_label_if_ready(c: ScgiRtorrentClient, row: dict) -> bool:
    """Drop the temporary label once the torrent was started or completed."""
    if POST_CHECK_DOWNLOAD_LABEL not in _label_names(row.get("label")) or row.get("hashing"):
        return False
    if not (row.get("complete") or row.get("state")):
        return False
    clear_post_check_download_label(c, str(row.get("hash") or ""), str(row.get("label") or ""))
    row["label"] = _label_value([x for x in _label_names(row.get("label")) if x != POST_CHECK_DOWNLOAD_LABEL])
    row["post_check"] = False
    return True


def _reconcile_pause_markers(c: ScgiRtorrentClient, rows: list[dict]) -> list[dict]:
    """Handle torrents that carry the user's pause marker but are transferring.

    d.pause is not stored in the rTorrent session, so every paused torrent starts
    again when rTorrent restarts. The marker remembers the process it was set in:
    after a restart the pause is applied again, otherwise somebody resumed the
    torrent outside pyTorrent and the marker is outdated.
    """
    active = [row for row in rows if str(row.get("pause_marker") or "").startswith("1") and row.get("state") and row.get("active") and not row.get("hashing") and not row.get("after_check")]
    if not active:
        return []
    marker = pause_marker_value(c)
    restarted = [row for row in active if row["pause_marker"] != marker]
    resumed = [row for row in active if row["pause_marker"] == marker]
    changes: list[dict] = []
    if restarted:
        by_hash = {row["hash"]: row for row in restarted}
        for h, item in pause_many(c, [row["hash"] for row in restarted]).items():
            changes.append({"hash": h, "action": "restore_pause_after_rtorrent_restart", "ok": item["ok"]})
            row = by_hash[h]
            if item.get("after"):
                _apply_state_to_row(row, item["after"])
            row["pause_marker"] = marker
    if resumed:
        c.multicall([("d.custom.set", row["hash"], PY_MANUAL_PAUSE_FIELD, "") for row in resumed])
        for row in resumed:
            row["pause_marker"] = ""
            changes.append({"hash": row["hash"], "action": "clear_outdated_pause_marker", "ok": True})
    return changes


def apply_post_check_policy(profile: dict, rows: list[dict], previous_rows: dict[str, dict] | None = None) -> list[dict]:
    """Finish hash checks and repair state that rTorrent changed on its own.

    Only torrents that carry a stored intent cause extra calls, so a normal
    refresh costs nothing. A problem with one torrent never hides the list.
    """
    profile_id = int(profile.get("id") or 0)
    c = client_for(profile)
    changes: list[dict] = []
    for row in rows:
        h = str(row.get("hash") or "")
        # After a check that never began the stored intent stays for the next one.
        if not h or row.get("hashing") or row.get("check_failed"):
            continue
        intent = str(row.get("after_check") or "")
        key = (profile_id, h)
        try:
            if intent:
                action_name, state = finish_hash_check(c, h, intent, complete=bool(row.get("complete")))
                _apply_state_to_row(row, state)
                _AFTER_CHECK_ATTEMPTS.pop(key, None)
                changes.append({"hash": h, "action": action_name, "complete": bool(row.get("complete")), "status": state.get("status")})
            elif _cleanup_post_check_label_if_ready(c, row):
                changes.append({"hash": h, "action": "remove_post_check_label"})
        except Exception as exc:
            if is_rtorrent_unavailable_error(exc):
                # The intent stays stored in rTorrent, so the next refresh continues here.
                return changes
            changes.append({"hash": h, "action": "post_check_policy_failed", "error": str(exc)})
            if intent and not _is_missing_info_hash_error(exc):
                _AFTER_CHECK_ATTEMPTS[key] = _AFTER_CHECK_ATTEMPTS.get(key, 0) + 1
                if _AFTER_CHECK_ATTEMPTS[key] >= _AFTER_CHECK_MAX_ATTEMPTS:
                    _AFTER_CHECK_ATTEMPTS.pop(key, None)
                    try:
                        c.call("d.custom.set", h, PY_AFTER_CHECK_FIELD, "")
                        row["after_check"] = ""
                    except Exception:
                        return changes
    try:
        changes.extend(_reconcile_pause_markers(c, rows))
    except Exception as exc:
        changes.append({"action": "pause_marker_check_failed", "error": str(exc)})
    return changes


LIVE_TORRENT_FIELDS = [
    "d.hash=", "d.state=", "d.complete=", "d.size_bytes=", "d.completed_bytes=",
    "d.ratio=", "d.up.rate=", "d.down.rate=", "d.up.total=", "d.down.total=",
    "d.peers_connected=", "d.peers_complete=", "d.message=", "d.hashing=", "d.is_active=",
    "d.is_open=", "d.custom1=", f"d.custom={PY_MANUAL_PAUSE_FIELD}", f"d.custom={PY_AFTER_CHECK_FIELD}",
]

TORRENT_FIELDS = LIVE_TORRENT_FIELDS + [
    "d.name=", "d.priority=", "d.directory=", "d.base_path=", "d.creation_date=",
    "d.custom=py_ratio_group", "d.is_multi_file=",
]

# Available only in some rTorrent versions or forks.
TORRENT_OPTIONAL_FIELDS = [
    "d.timestamp.last_active=",
    "d.timestamp.finished=",
]

# Aggregate-only fields used by the cached torrent statistics collector.
# d.size_bytes equals the sum of file sizes and d.size_files equals the
# number of rows/files exposed by f.multicall, without querying each torrent.
TORRENT_STATS_FIELDS = [
    "d.complete=", "d.size_bytes=", "d.size_files=",
    "d.peers_connected=", "d.peers_complete=", "d.down.rate=", "d.up.rate=",
]


def human_duration(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    if seconds <= 0:
        return '-'
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _display_path(data: dict) -> str:
    base_path = str(data.get("d.base_path=") or "")
    directory = str(data.get("d.directory=") or "")
    source = base_path if base_path and base_path != "/" else directory if data.get("d.is_multi_file=") and directory != "/" else ""
    if source:
        # d.base_path is outdated while a moved torrent is closed; the directory is what rTorrent will use.
        if base_path and directory and not data.get("d.is_open=") and not base_path.startswith(directory.rstrip("/")):
            source = directory if data.get("d.is_multi_file=") else directory.rstrip("/") + "/file"
        parent = posixpath.dirname(source.rstrip("/")) or "/"
        return parent if parent == "/" else parent.rstrip("/") + "/"
    return directory if directory in {"", "/"} else directory.rstrip("/") + "/"


def _data_name(data: dict) -> str:
    """Return the name of the file or directory on disk when it differs from the torrent name."""
    source = str(data.get("d.base_path=") or "")
    if data.get("d.is_multi_file=") and not data.get("d.is_open="):
        source = str(data.get("d.directory=") or "") or source
    name = posixpath.basename(source.rstrip("/"))
    return "" if name == str(data.get("d.name=") or "") else name


def _normalize_live(data: dict) -> dict:
    """Build the volatile part of a torrent row; full and live rows share it, so they cannot disagree."""
    def number(field: str) -> int:
        return int(data.get(field) or 0)

    size, completed, complete = number("d.size_bytes="), number("d.completed_bytes="), number("d.complete=")
    down_rate, up_rate = number("d.down.rate="), number("d.up.rate=")
    up_total, down_total = number("d.up.total="), number("d.down.total=")
    remaining = 0 if complete else max(0, size - completed)
    eta_seconds = int(remaining / down_rate) if down_rate > 0 else 0
    label, message = str(data.get("d.custom1=") or ""), str(data.get("d.message=") or "")
    pause_marker = str(data.get(f"d.custom={PY_MANUAL_PAUSE_FIELD}") or "").strip()
    state = classify(
        state=number("d.state="), active=number("d.is_active="), hashing=number("d.hashing="), complete=complete,
        label=label, message=message, pause_marker=pause_marker.startswith("1"), check_failed=bool(data.get("check_failed")),
    )
    return {
        "hash": str(data.get("d.hash=") or ""),
        "state": number("d.state="),
        "active": number("d.is_active="),
        "open": number("d.is_open="),
        "paused": state["paused"],
        "queued": state["queued"],
        "complete": complete,
        "completed_bytes": completed,
        "progress": round(completed / size * 100, 2) if size else 100.0 if complete else 0.0,
        "ratio": round(number("d.ratio=") / 1000, 3),
        "up_rate": up_rate,
        "up_rate_h": human_rate(up_rate),
        "down_rate": down_rate,
        "down_rate_h": human_rate(down_rate),
        "eta_seconds": eta_seconds,
        "eta_h": human_duration(eta_seconds) if eta_seconds else "-",
        "up_total": up_total,
        "up_total_h": human_size(up_total),
        "down_total": down_total,
        "down_total_h": human_size(down_total),
        "to_download": remaining,
        "to_download_h": human_size(remaining) if remaining else "",
        "peers": number("d.peers_connected="),
        "seeds": number("d.peers_complete="),
        "label": label,
        "message": message,
        "check_failed": bool(data.get("check_failed")),
        "status": state["status"],
        "post_check": state["post_check"],
        "hashing": number("d.hashing="),
        "pause_marker": pause_marker,
        "after_check": str(data.get(f"d.custom={PY_AFTER_CHECK_FIELD}") or "").strip(),
        "last_activity": int(time.time()) if down_rate > 0 or up_rate > 0 else number("d.timestamp.last_active="),
    }


def _normalize_full(data: dict) -> dict:
    row = _normalize_live(data)
    size = int(data.get("d.size_bytes=") or 0)
    row.update({
        "name": str(data.get("d.name=") or ""),
        "size": size,
        "size_h": human_size(size),
        "priority": int(data.get("d.priority=") or 0),
        "path": _display_path(data),
        "file_name": _data_name(data),
        "created": int(data.get("d.creation_date=") or 0),
        "completed_at": int(data.get("d.timestamp.finished=") or 0),
        "ratio_group": str(data.get("d.custom=py_ratio_group") or ""),
    })
    return row


def _list_downloads(profile: dict, fields: list[str], optional: list[str] | None = None) -> list[dict]:
    """Read fields of all torrents with one d.multicall2 and return them by field name.

    A field this rTorrent does not know is remembered for the endpoint and left
    out from then on. Only a semantic answer triggers that; transport errors raise.
    """
    c = client_for(profile)
    unsupported = c.endpoint.unsupported_fields
    optional = list(optional or [])
    while True:
        active = [field for field in [*fields, *optional] if field not in unsupported]
        try:
            rows = c.call("d.multicall2", "", "main", *active) or []
        except Fault as exc:
            message = str(exc)
            rejected = next((field for field in active if f"{field.split('=')[0]}\"" in message or f"{field.split('=')[0]}'" in message), None)
            if rejected is None:
                rejected = next((field for field in active if field in optional), None)
            if rejected is None or rejected == "d.hash=":
                raise
            unsupported.add(rejected)
            continue
        result = [dict(zip(active, row)) for row in rows]
        if "d.hashing=" in active:
            failed = failed_checks([(row["d.hash="], row["d.hashing="], row["d.is_open="]) for row in result if row["d.hashing="]])
            for row in result:
                if failed and row["d.hash="] in failed:
                    row.update({"check_failed": True, "d.hashing=": 0, "d.message=": row.get("d.message=") or CHECK_FAILED_MESSAGE})
        return result


def list_torrent_live_stats(profile: dict) -> list[dict]:
    """Return lightweight live torrent stats for the fast poller."""
    return [_normalize_live(row) for row in _list_downloads(profile, LIVE_TORRENT_FIELDS)]


def list_torrent_aggregate_stats(profile: dict) -> list[dict]:
    """Return aggregate fields needed by torrent_stats in one d.multicall2."""
    names = ("complete", "size", "file_count", "peers", "seeds", "down_rate", "up_rate")
    return [
        {name: int(row.get(field) or 0) for name, field in zip(names, TORRENT_STATS_FIELDS)}
        for row in _list_downloads(profile, TORRENT_STATS_FIELDS)
    ]


def list_torrents(profile: dict) -> list[dict]:
    return [_normalize_full(row) for row in _list_downloads(profile, TORRENT_FIELDS, TORRENT_OPTIONAL_FIELDS)]


def torrent_peers(profile: dict, torrent_hash: str) -> list[dict]:
    rows = client_for(profile).call(
        "p.multicall", torrent_hash, "",
        "p.address=", "p.client_version=", "p.completed_percent=", "p.down_rate=", "p.up_rate=", "p.port=",
        "p.is_encrypted=", "p.is_incoming=", "p.is_snubbed=", "p.banned=",
    ) or []
    return [
        {
            "index": index,
            "ip": row[0],
            "client": row[1],
            "completed": int(row[2] or 0),
            "down_rate": int(row[3] or 0),
            "down_rate_h": human_rate(row[3] or 0),
            "up_rate": int(row[4] or 0),
            "up_rate_h": human_rate(row[4] or 0),
            "port": int(row[5] or 0),
            "encrypted": bool(row[6]),
            "incoming": bool(row[7]),
            "snubbed": bool(row[8]),
            "banned": bool(row[9]),
        }
        for index, row in enumerate(rows)
    ]


def _tracker_target(torrent_hash: str, index: int) -> str:
    return f"{torrent_hash}:t{int(index)}"


def _tracker_int(value, default=None):
    try:
        if value is None or value == "":
            return default
        return int(value)
    except Exception:
        return default


def torrent_trackers(profile: dict, torrent_hash: str) -> list[dict]:
    rows = client_for(profile).call(
        "t.multicall", torrent_hash, "",
        "t.url=", "t.is_enabled=", "t.scrape_complete=", "t.scrape_incomplete=", "t.scrape_downloaded=",
        "t.activity_time_last=", "t.scrape_time_last=", "t.activity_time_next=",
    ) or []
    trackers = []
    for index, row in enumerate(rows):
        seeds, peers, downloaded, last_activity, last_scrape, next_activity = (_tracker_int(value, 0) for value in row[2:8])
        has_scrape = any((last_scrape, seeds, peers, downloaded))
        trackers.append({
            "index": index,
            "url": str(row[0] or ""),
            "enabled": bool(row[1]),
            "seeds": seeds if has_scrape else None,
            "peers": peers if has_scrape else None,
            "downloaded": downloaded if has_scrape else None,
            "has_scrape": has_scrape,
            "last_announce": last_activity or last_scrape,
            "next_announce": next_activity,
        })
    return trackers


def torrent_tracker_urls(profile: dict, hashes: list[str]) -> dict[str, list[dict]]:
    """Return tracker addresses of many torrents with one request; torrents that are gone are left out."""
    values = client_for(profile).multicall([("t.multicall", h, "", "t.url=") for h in hashes])
    return {h: [{"url": str(row[0] or "")} for row in value or []] for h, value in zip(hashes, values) if not isinstance(value, Fault)}


def _validated_tracker_url(value) -> str:
    url = str(value or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https", "udp", "dht"} or not (parsed.hostname or parsed.scheme == "dht") or any(ch.isspace() for ch in url):
        raise ValueError("Tracker URL must start with http://, https:// or udp://")
    return url


def tracker_action(profile: dict, torrent_hash: str, action_name: str, payload: dict | None = None) -> dict:
    payload = payload or {}
    c = client_for(profile)
    if action_name == "reannounce":
        c.call("d.tracker_announce", torrent_hash)
        return {"ok": True, "method": "d.tracker_announce"}
    if action_name == "add":
        url = _validated_tracker_url(payload.get("url"))
        current = torrent_trackers(profile, torrent_hash)
        if any(item["url"] == url for item in current):
            raise ValueError("This tracker is already attached to the torrent")
        # A new group at the end keeps the announce order of the existing trackers.
        c.call("d.tracker.insert", torrent_hash, min(len(current), 32), url)
        return {"ok": True, "method": "d.tracker.insert"}
    if action_name in {"enable", "disable", "delete", "remove"}:
        # rTorrent has no command that deletes a tracker; a disabled tracker is never contacted.
        index = int(payload.get("index", -1))
        trackers = torrent_trackers(profile, torrent_hash)
        if not 0 <= index < len(trackers):
            raise ValueError("Invalid tracker index")
        enabled = action_name == "enable"
        if not enabled and not any(item["enabled"] for item in trackers if item["index"] != index):
            raise ValueError("Cannot disable the last active tracker")
        c.call("t.is_enabled.set", _tracker_target(torrent_hash, index), 1 if enabled else 0)
        return {"ok": True, "method": "t.is_enabled.set", "enabled": enabled}
    raise ValueError(f"Unknown tracker action: {action_name}")


def recreate_files_hash(c: ScgiRtorrentClient, torrent_hash: str) -> dict:
    """Delete the data of a torrent and download it again.

    rTorrent rebuilds files only when they are missing, so the data is removed
    first. The previous state (running, paused or stopped) is stored on the
    torrent and restored when the hash check of the empty data ends.
    """
    h = str(torrent_hash or "")
    before = read_state(c, h)
    mode = AFTER_CHECK_PAUSED if before["paused"] else AFTER_CHECK_RUNNING if before["state"] else AFTER_CHECK_STOPPED
    wait_until_checked(c, h)
    removed = _remove_torrent_data(c, h)
    commands = ["d.stop", "d.close", "remote.rm"]
    c.call("f.multicall", h, "", "f.set_create_queued=0", "f.set_resize_queued=0")
    commands += ["f.set_create_queued", "f.set_resize_queued"]
    result = check_hash(c, h, after=mode)
    return {
        **removed, "before": before, "restore_mode": mode, "commands": commands + result["commands"],
        "after": result["after"], "ok": result["ok"], **({"error": result["error"]} if result.get("error") else {}),
    }


_ACTION_BATCH_SIZE = 25
_STATE_ACTIONS = {
    "start": start_many, "resume": start_many, "unpause": start_many,
    "stop": stop_many, "pause": pause_many, "recheck": check_many,
}


def _action_summary(results: list[dict], requested: int, **extra) -> dict:
    failed = [item for item in results if item.get("error")]
    summary = {"ok": True, "count": len(results) - len(failed), "requested_count": requested, "results": results, **extra}
    if failed:
        summary["failed_count"] = len(failed)
        summary["errors"] = [{"hash": item.get("hash"), "error": item.get("error")} for item in failed[:20]]
        real = [item for item in failed if item.get("skipped") != "missing_info_hash"]
        if real and len(failed) == len(results):
            # Nothing worked: the job must not be shown as done.
            summary["ok"] = False
            summary["error"] = str(real[0].get("error"))
    return summary


def _compact_item(item: dict) -> dict:
    """Keep the useful part of a state change; full snapshots of thousands of torrents bloat the job log."""
    keep = ("state", "active", "open", "hashing", "status")
    output = dict(item)
    for key in ("before", "after"):
        if isinstance(output.get(key), dict):
            output[key] = {name: output[key].get(name) for name in keep}
    return output


def _shared_data_owners(location: TorrentLocation, everything: list[TorrentLocation], selected: set[str]) -> list[TorrentLocation]:
    """Return torrents outside the job whose data would be moved along with this one."""
    return [
        item for item in everything
        if item.hash != location.hash and item.data_path and paths_overlap(item.data_path, location.data_path)
        and not (item.hash in selected and item.data_path == location.data_path)
    ]


def _set_directory(c: ScgiRtorrentClient, location: TorrentLocation, path: str) -> None:
    """Point a closed torrent at a new parent directory without renaming its data directory."""
    root = posixpath.basename(location.data_path.rstrip("/")) if location.data_path else ""
    if location.is_multi_file and root and root != location.name:
        c.call("d.directory_base.set", location.hash, _remote_join(path, root))
    else:
        c.call("d.directory.set", location.hash, path)


def _restore_after_move(c: ScgiRtorrentClient, h: str, before: dict, *, recheck: bool, keep_seeding: bool) -> dict:
    """Return a torrent to the state it had before it was closed for the move."""
    mode = AFTER_CHECK_RUNNING if keep_seeding else before.get("mode") or AFTER_CHECK_STOPPED
    if recheck:
        result = check_hash(c, h, after=f"{mode}:{1 if before.get('complete') else 0}")
        return {"rechecked": result["ok"], **({"recheck_error": result.get("error")} if not result["ok"] else {})}
    if mode == AFTER_CHECK_STOPPED:
        return {}
    result = start_or_resume_hash(c, h)
    if result["ok"] and mode == AFTER_CHECK_PAUSED:
        result = pause_hash(c, h)
    return {"started_after_move": result["ok"], **({"start_after_move_error": result.get("error")} if not result["ok"] else {})}


def _move_torrents(c: ScgiRtorrentClient, hashes: list[str], payload: dict, *, saved: dict, save_state, done) -> None:
    path = _remote_clean_path(payload.get("path") or "")
    if not path or not path.startswith("/"):
        raise ValueError("Missing or invalid target path")
    move_data = bool(payload.get("move_data"))
    recheck = bool(payload.get("recheck", move_data)) and move_data
    keep_seeding = bool(payload.get("keep_seeding"))
    overwrite = payload.get("overwrite_existing") is True
    everything = all_torrent_locations(c) if move_data else []
    selected = set(hashes)
    for h in hashes:
        item = {"hash": h, "path": path, "move_data": move_data, "keep_seeding": keep_seeding}
        try:
            location = torrent_locations(c, [h])[h]
            if location is None:
                raise MissingTorrentError(f"Could not find info-hash {h}")
            if h not in saved:
                state = read_state(c, h)
                mode = AFTER_CHECK_PAUSED if state["paused"] or state["manual_pause"] and state["state"] else AFTER_CHECK_RUNNING if state["state"] else AFTER_CHECK_STOPPED
                # Saved before the torrent is closed, so a repeated job still knows that it was running.
                saved[h] = {"mode": mode, "complete": bool(state["complete"])}
                save_state()
            before = saved[h]
            src = location.data_path
            dst = _remote_join(path, posixpath.basename(src.rstrip("/"))) if src else ""
            physical = move_data and bool(src) and src != dst
            if physical:
                shared = _shared_data_owners(location, everything, selected)
                if shared:
                    raise RuntimeError(f"The data directory is shared with {len(shared)} other torrent(s), for example {shared[0].name}. Move them together or move the data manually.")
                src_exists, dst_exists = _remote_paths_exist(c, [src, dst])
                if not src_exists and not dst_exists:
                    physical = False
                    item.update({"move_data": False, "skipped": "no data on disk yet, only the directory was changed"})
                elif src_exists and dst_exists and not overwrite and h not in (saved.get("__moving") or []):
                    raise RuntimeError(f"Destination already exists: {dst}")
            elif move_data:
                item["skipped"] = "source and destination are the same" if src else "data path is not known yet, only the directory was changed"
            wait_until_checked(c, h)
            # rTorrent accepts a new directory for an open torrent, but keeps writing to the old files.
            c.multicall([("d.stop", h), ("d.close", h)])
            try:
                if physical:
                    saved["__moving"] = [*(saved.get("__moving") or []), h]
                    save_state()
                    _run_remote_move(c, src, dst, overwrite_existing=overwrite)
                    item.update({"moved_from": src, "moved_to": dst})
                _set_directory(c, location, path)
            except Exception as exc:
                if not is_rtorrent_unavailable_error(exc):
                    # The torrent still points at its old, complete data; bring it back to work.
                    _restore_after_move(c, h, before, recheck=False, keep_seeding=False)
                raise
            item.update(_restore_after_move(c, h, before, recheck=recheck and physical, keep_seeding=keep_seeding))
            item["ok"] = True
        except Exception as exc:
            if is_rtorrent_unavailable_error(exc):
                raise
            if _is_missing_info_hash_error(exc):
                item.update(_missing_info_hash_item(h, exc, _job_context_item(payload, h)))
            else:
                item.update({"ok": False, "error": str(exc)})
        saved.pop(h, None)
        if item.get("ok"):
            saved["__moving"] = [other for other in saved.get("__moving") or [] if other != h]
        # Otherwise a retry may find a finished copy at the destination and has to know that it is its own.
        done(h, item)


def _remove_torrents(c: ScgiRtorrentClient, hashes: list[str], payload: dict, *, done) -> None:
    remove_data = bool(payload.get("remove_data"))
    locations = LocationIndex(c)
    deadline = time.monotonic() + 120.0
    for h in hashes:
        item: dict = {"hash": h}
        try:
            wait_until_checked(c, h, max(0.0, deadline - time.monotonic()))
            if remove_data:
                item.update(_remove_torrent_data(c, h, locations))
            try:
                c.call("d.erase", h)
            except RtorrentUnavailableError as exc:
                if not exc.ambiguous:
                    raise
                # The answer got lost. Whether the torrent is still there is the only thing that matters.
                time.sleep(0.5)
                if read_states(c, [h])[h] is not None:
                    raise
            locations.forget(h)
            item["ok"] = True
        except Exception as exc:
            if is_rtorrent_unavailable_error(exc):
                raise
            if _is_missing_info_hash_error(exc):
                item.update(_missing_info_hash_item(h, exc, _job_context_item(payload, h)))
            else:
                item.update({"ok": False, "error": str(exc)})
        done(h, item)


def _failed_hashes(results: list[dict]) -> set[str]:
    return {str(item.get("hash")) for item in results if item.get("error") and item.get("skipped") != "missing_info_hash"}


def forget_failed_results(state: dict) -> dict:
    """Return a checkpoint in which torrents that ended with an error are waiting again."""
    failed = _failed_hashes(state.get("results") or [])
    if not failed:
        return state
    return {
        **state,
        "completed_hashes": [h for h in state.get("completed_hashes") or [] if str(h) not in failed],
        "results": [item for item in state.get("results") or [] if str(item.get("hash")) not in failed],
    }


def action(profile: dict, torrent_hashes: list[str], name: str, payload: dict | None = None, checkpoint=None, resume_state: dict | None = None) -> dict:
    """Run one user or automation action for many torrents.

    A problem with one torrent is recorded for that torrent and the job goes on.
    When rTorrent itself is unavailable the job stops with an error and can be
    continued later from its checkpoint.
    """
    hashes = _unique_torrent_hashes(torrent_hashes)
    payload = payload or {}
    resume_state = resume_state or {}
    completed = [str(x) for x in (resume_state.get("completed_hashes") or [])]
    results = list(resume_state.get("results") or [])
    saved = dict(resume_state.get("pre_states") or {})
    pending = [h for h in hashes if h not in set(completed)]
    requested = len(hashes)
    c = client_for(profile)

    def save_state() -> None:
        if checkpoint:
            checkpoint({"completed_hashes": sorted(completed), "results": results, "pre_states": saved}, len(completed), requested)

    def done(h: str, item: dict, *, save: bool = True) -> None:
        completed.append(h)
        results.append(item)
        if save:
            save_state()

    batches = [pending[offset:offset + _ACTION_BATCH_SIZE] for offset in range(0, len(pending), _ACTION_BATCH_SIZE)]

    if name in _STATE_ACTIONS:
        for batch in batches:
            for h, item in _STATE_ACTIONS[name](c, batch).items():
                if item.get("skipped") == "missing_info_hash":
                    item = _missing_info_hash_item(h, RuntimeError(item["error"]), _job_context_item(payload, h))
                done(h, _compact_item(item), save=False)
            save_state()
        return _action_summary(results, requested, remove_data=False)

    if name in {"set_label", "set_ratio_group", "reannounce"}:
        extra: dict = {}
        if name == "set_label":
            extra = {"label": str(payload.get("label") or "").strip()}
            command: tuple = ("d.custom1.set", extra["label"])
        elif name == "set_ratio_group":
            extra = {"ratio_group": str(payload.get("ratio_group") or "").strip()}
            command = ("d.custom.set", "py_ratio_group", extra["ratio_group"])
        else:
            command = ("d.tracker_announce",)
        for batch in batches:
            for h, value in zip(batch, c.multicall([(command[0], h, *command[1:]) for h in batch])):
                item = {"hash": h, **extra}
                if isinstance(value, Fault):
                    if _is_missing_info_hash_error(value):
                        item.update(_missing_info_hash_item(h, value, _job_context_item(payload, h)))
                    else:
                        item.update({"ok": False, "error": value.faultString})
                done(h, item, save=False)
            save_state()
        return _action_summary(results, requested, **extra)

    if name == "edit_labels":
        # Labels are read just before the change, because Smart Queue keeps its own marks there.
        category, known = payload.get("category"), set(payload.get("categories") or [])
        add, remove = label_names(",".join(payload.get("add") or [])), set(payload.get("remove") or [])
        replace, keep = payload.get("replace"), set(payload.get("keep") or [])
        for batch in batches:
            calls, items = [], []
            for h, value in zip(batch, c.multicall([("d.custom1", h) for h in batch])):
                if isinstance(value, Fault):
                    done(h, _missing_info_hash_item(h, value, _job_context_item(payload, h)) if _is_missing_info_hash_error(value) else {"hash": h, "ok": False, "error": value.faultString}, save=False)
                    continue
                labels = [label for label in label_names(value) if label not in remove]
                if replace is not None:
                    labels = list(replace) + [label for label in labels if label in keep and label not in replace]
                if category is not None:
                    current = label_category(labels, known)
                    labels = ([category] if category else []) + [label for label in labels if label not in {current, category}]
                labels += [label for label in add if label not in labels]
                items.append({"hash": h, "label": label_value(labels)})
                calls.append(("d.custom1.set", h, items[-1]["label"]))
            for item, value in zip(items, c.multicall(calls) if calls else []):
                if isinstance(value, Fault):
                    item.update({"ok": False, "error": value.faultString})
                done(item["hash"], item, save=False)
            save_state()
        return _action_summary(results, requested)

    if name == "move":
        _move_torrents(c, pending, payload, saved=saved, save_state=save_state, done=done)
        return _action_summary(results, requested, move_data=bool(payload.get("move_data")), keep_seeding=bool(payload.get("keep_seeding")))

    if name == "remove":
        _remove_torrents(c, pending, payload, done=done)
        return _action_summary(results, requested, remove_data=bool(payload.get("remove_data")))

    if name == "recreate_files":
        for h in pending:
            try:
                item = _compact_item(recreate_files_hash(c, h))
            except Exception as exc:
                if is_rtorrent_unavailable_error(exc):
                    raise
                if _is_missing_info_hash_error(exc):
                    item = _missing_info_hash_item(h, exc, _job_context_item(payload, h))
                else:
                    item = {"hash": h, "ok": False, "error": str(exc)}
            done(h, item)
        return _action_summary(results, requested, remove_data=False)

    raise ValueError(f"Unknown action: {name}")


def validate_torrent_uri(uri: str) -> str:
    """Accept only links. rTorrent would treat anything else as a path on its own host."""
    text = str(uri or "").strip()
    scheme = text.split(":", 1)[0].lower() if ":" in text else ""
    if scheme == "magnet":
        if "xt=urn:bt" not in unquote(text).lower():
            raise ValueError("The magnet link has no torrent hash")
        return text
    if scheme in {"http", "https"} and urlparse(text).hostname:
        return text
    raise ValueError("Only magnet:, http:// and https:// links can be added")


_READY_DIRECTORIES: dict[tuple, float] = {}
_READY_DIRECTORY_SECONDS = 600.0


def _create_directory(c: ScgiRtorrentClient, directory: str) -> None:
    """Create the target directory of a new torrent.

    rTorrent creates only the last directory itself. When more is missing, the
    torrent stays inactive, and versions before 0.16.32 do not even say why.
    """
    path = _remote_clean_path(directory)
    key, now = (c.host, c.port, c.path, path), time.monotonic()
    if not path.startswith("/") or now - _READY_DIRECTORIES.get(key, -_READY_DIRECTORY_SECONDS) < _READY_DIRECTORY_SECONDS:
        return
    try:
        _rt_execute_allow_timeout(c, "execute.throw", "mkdir", "-p", "--", path)
    except RtorrentUnavailableError:
        raise
    except Exception as exc:
        # The torrent is added anyway and shows the problem of the disk itself.
        LOGGER.warning("Directory %s was not created: %s", path, exc)
        return
    if len(_READY_DIRECTORIES) > 1000:
        _READY_DIRECTORIES.clear()
    _READY_DIRECTORIES[key] = now


def add_magnet(profile: dict, uri: str, start: bool = True, directory: str = "", label: str = "") -> dict:
    uri = validate_torrent_uri(uri)
    c = client_for(profile)
    _create_directory(c, directory)
    c.call("load.start_verbose" if start else "load.verbose", "", uri, *_load_commands(directory, label))
    return {"ok": True}


def set_limits(profile: dict, down: int | None, up: int | None):
    """Set global speed limits in bytes/s. Both limits change together or not at all."""
    c = client_for(profile)
    changes = [
        (f"throttle.global_{name}.max_rate", max(0, int(value)))
        for name, value in (("down", down), ("up", up)) if value is not None
    ]
    if not changes:
        return {"ok": True, "down": 0, "up": 0}
    previous = c.multicall([(getter,) for getter, _value in changes])
    values = c.multicall([(f"{getter}.set", "", value) for getter, value in changes])
    failed = [value for value in values if isinstance(value, Fault)]
    if failed:
        rollback = [(f"{getter}.set", "", int(old or 0)) for (getter, _value), old in zip(changes, previous) if not isinstance(old, Fault)]
        if rollback:
            c.multicall(rollback)
        raise RuntimeError(f"rTorrent rejected the speed limit: {failed[0].faultString}")
    from .system import clear_status_meta_cache
    clear_status_meta_cache(int(profile.get("id") or 0))
    return {"ok": True, "down": int(down or 0), "up": int(up or 0)}


def _wait_until_loaded(c: ScgiRtorrentClient, info_hash: str, timeout: float = 5.0) -> bool:
    """load.* reports success before the torrent exists, and also when rTorrent rejects the file later."""
    deadline = time.monotonic() + timeout
    while True:
        if read_states(c, [info_hash])[info_hash] is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.15)


def add_torrent_raw(profile: dict, data: bytes, start: bool = True, directory: str = "", label: str = "", file_priorities: list[dict] | None = None, *, client: ScgiRtorrentClient | None = None, directory_base: bool = False, first_last: bool = False) -> dict:
    """Load raw torrent metadata and confirm that rTorrent really has the torrent."""
    from ..torrent_meta import parse_torrent
    c = client or client_for(profile)
    info_hash = str(parse_torrent(data).get("info_hash") or "").upper()
    if not info_hash:
        raise ValueError("This is not a valid .torrent file")
    if read_states(c, [info_hash])[info_hash] is not None:
        return {"ok": True, "info_hash": info_hash, "skipped": "already_loaded"}
    if not directory_base:
        _create_directory(c, directory)
    # A file selection has to be in place before the first byte is requested.
    method = "load.raw" if file_priorities or first_last or not start else "load.raw_start"
    try:
        c.call(method, "", Binary(data), *_load_commands(directory, label, directory_base=directory_base))
    except RtorrentUnavailableError as exc:
        if not exc.ambiguous:
            raise
    if not _wait_until_loaded(c, info_hash):
        return {"ok": False, "info_hash": info_hash, "error": "rTorrent did not accept the .torrent file. Its log contains the reason."}
    if file_priorities:
        selection = set_file_priorities(profile, info_hash, file_priorities)
        if selection["errors"]:
            return {"ok": False, "info_hash": info_hash, "error": f"The torrent was added stopped, because the file selection failed: {selection['errors'][0]['error']}"}
    if first_last:
        c.call("f.multicall", info_hash, "", "f.prioritize_first.enable=", "f.prioritize_last.enable=")
        c.call("d.update_priorities", info_hash)
    if start and (file_priorities or first_last):
        started = start_or_resume_hash(c, info_hash)
        if not started["ok"]:
            return {"ok": False, "info_hash": info_hash, "error": started.get("error") or "The torrent was added but did not start"}
    return {"ok": True, "info_hash": info_hash}


__all__ = [
    name for name in globals()
    if not name.startswith("__") and name not in {"annotations"}
]
