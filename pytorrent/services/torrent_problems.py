"""Groups the messages of all torrents, so that one broken tracker is one line instead of a thousand."""
from __future__ import annotations

import re

from . import tracker_cache
from .torrent_cache import torrent_cache

MAX_GROUPS = 100
MAX_HASHES = 5000

# The first kind with a matching word wins, so the specific reasons come before the general ones.
KINDS = {
    "storage": {"title": "Files or disk", "advice": "Check that the disk is mounted, has free space and that rTorrent may write there, then start the torrents again."},
    "missing": {"title": "Missing or damaged data", "advice": "These torrents were complete. Check the disk and the path first and run the check again. Start downloads the missing parts."},
    "deleted": {"title": "Removed from the tracker", "advice": "The tracker does not know these torrents any more. Look for a newer version or remove them."},
    "access": {"title": "Access refused by the tracker", "advice": "The passkey, the account or the client is not accepted. Download the .torrent files again or check the account."},
    "limit": {"title": "Tracker limit reached", "advice": "Too many active torrents or announces. Smart Queue can lower the number of active torrents."},
    "connection": {"title": "Tracker does not answer", "advice": "Usually temporary. When it lasts for days, the tracker may be gone."},
    "other": {"title": "Other tracker messages", "advice": ""},
}
# These have nothing to do with a tracker.
_LOCAL_KINDS = {"storage", "missing"}
_WORDS = (
    ("deleted", ("unregistered", "not registered", "torrent not found", "unknown torrent", "infohash not found", "info_hash not found", "info hash not found", "not authorized for use", "torrent has been deleted", "torrent has been nuked", "trumped")),
    ("access", ("passkey", "not authorized", "unauthorized", "forbidden", "access denied", "invalid key", "banned", "disabled account", "client is not", "not allowed", "http code 401", "http code 403")),
    ("limit", ("too many", "slot", "limit", "too often", "slow down", "http code 429")),
    ("connection", ("timed out", "timeout", "could not", "couldn't", "resolv", "refused", "unreachable", "no route", "ssl", "certificate", "bad gateway", "unavailable", "http code 5", "connection", "error", "fail")),
)


def classify(status: str, message: str) -> str:
    """Return the kind of a problem, or an empty text for a message that is not one."""
    if status == "Error":
        return "storage"
    if status == "Missing data":
        return "missing"
    text = message.lower()
    for kind, words in _WORDS:
        if any(word in text for word in words):
            return kind
    return "other" if "tracker" in text else ""


def _pattern(message: str) -> str:
    # Times, sizes and hashes differ between torrents that have the same problem.
    text = re.sub(r"\b[0-9a-f]{16,}\b", "…", message.lower())
    return re.sub(r"\d{4,}", "…", text)[:200]


def _domains(profile_id: int, hashes: list[str]) -> dict[str, str]:
    """Return the tracker of each torrent from the cache; rTorrent does not say which tracker sent a message."""
    cached, _fresh = tracker_cache._read_cached(profile_id, hashes, 0)
    names = {}
    for torrent_hash, items in cached.items():
        domains = list(dict.fromkeys(str(item.get("domain") or "") for item in items if isinstance(item, dict) and item.get("domain")))
        names[torrent_hash] = "" if not domains else domains[0] if len(domains) == 1 else f"{domains[0]} and {len(domains) - 1} more"
    return names


def summary(profile_id: int) -> dict:
    """Return the problems of all torrents of a profile, the largest group first. Never asks rTorrent."""
    rows = []
    for row in torrent_cache.snapshot(profile_id):
        message = str(row.get("message") or "").strip()
        kind = classify(str(row.get("status") or ""), message)
        if kind == "missing":
            message = "The hash check found missing or damaged data"
        if kind:
            rows.append((row, message or "No reason reported", kind))
    domains = _domains(profile_id, [str(row.get("hash")) for row, _message, kind in rows if kind not in _LOCAL_KINDS])
    groups: dict[tuple, dict] = {}
    for row, message, kind in rows:
        torrent_hash = str(row.get("hash") or "")
        tracker = "" if kind in _LOCAL_KINDS else domains.get(torrent_hash, "")
        group = groups.setdefault((kind, tracker, _pattern(message)), {
            "kind": kind, "title": KINDS[kind]["title"], "advice": KINDS[kind]["advice"], "tracker": tracker,
            "message": message[:300], "count": 0, "hashes": [], "names": [],
        })
        group["count"] += 1
        if len(group["hashes"]) < MAX_HASHES:
            group["hashes"].append(torrent_hash)
        if len(group["names"]) < 3:
            group["names"].append(str(row.get("name") or torrent_hash))
    order = list(KINDS)
    ordered = sorted(groups.values(), key=lambda item: (order.index(item["kind"]), -item["count"]))
    return {"groups": ordered[:MAX_GROUPS], "group_count": len(ordered), "torrent_count": len(rows), "list_age_seconds": torrent_cache.age_seconds(profile_id)}
