"""Sends messages about a profile to services outside pyTorrent.

Events are collected for a few seconds, so 1000 finished torrents are one message. Sending runs in its
own thread and never delays the code that reported an event.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
import urllib.parse

from ..config import ALERTS_ALLOW_PRIVATE
from ..db import connect, utcnow
from . import safe_http

LOGGER = logging.getLogger(__name__)

EVENTS = {
    "completed": "Torrent finished downloading",
    "torrent_error": "Torrent stopped with a file or disk error, or missing data",
    "rtorrent_down": "rTorrent does not answer for more than 3 minutes",
    "rtorrent_up": "rTorrent answers again",
    "job_failed": "Job failed",
    "disk_full": "Downloads stopped because the disk is almost full",
}
# Log entries that are also events. The other events are reported directly.
LOG_EVENTS = {"torrent_completed": "completed", "torrent_error": "torrent_error", "job_failed": "job_failed", "job_timeout": "job_failed"}
KINDS = {
    "webhook": {"name": "Webhook (JSON)", "url": True, "recipient": False, "secret": "optional"},
    "discord": {"name": "Discord", "url": True, "recipient": False, "secret": ""},
    "ntfy": {"name": "ntfy", "url": True, "recipient": False, "secret": "optional"},
    "gotify": {"name": "Gotify", "url": True, "recipient": False, "secret": "required"},
    "telegram": {"name": "Telegram", "url": False, "recipient": True, "secret": "required"},
    "pushover": {"name": "Pushover", "url": False, "recipient": True, "secret": "required"},
}
URGENT_EVENTS = {"rtorrent_down", "torrent_error", "disk_full"}
# Pushover asks not to repeat a message that it refused.
PUSHOVER_REFUSED = "Pushover refused the message"
MAX_TARGETS = 10
COLLECT_SECONDS = 5.0
RETRY_SECONDS = (5, 30, 120)
MAX_WAITING = 200
MAX_LINES = 10

_lock = threading.Condition()
_pending: dict[tuple[int, str], dict] = {}
_deliveries: list[dict] = []
_thread: threading.Thread | None = None


# --- Settings ----------------------------------------------------------------

def _public(row: dict) -> dict:
    """The address of a webhook is a password as well, so only its host is shown."""
    host = urllib.parse.urlsplit(str(row.get("url") or "")).hostname or ""
    return {
        "id": int(row["id"]), "kind": row["kind"], "name": row["name"], "host": host, "recipient": row.get("recipient") or "",
        "has_secret": bool(row.get("secret")), "events": _events(row.get("events_json")), "enabled": bool(row.get("enabled")),
        "last_sent_at": row.get("last_sent_at"), "last_error": row.get("last_error") or "",
    }


def _events(text) -> list[str]:
    try:
        items = json.loads(text or "[]")
    except (TypeError, ValueError):
        items = []
    return [item for item in items if item in EVENTS] if isinstance(items, list) else []


def _rows(profile_id: int, *, only_enabled: bool = False) -> list[dict]:
    with connect() as conn:
        return [dict(row) for row in conn.execute(
            f"SELECT * FROM alert_targets WHERE profile_id=?{' AND enabled=1' if only_enabled else ''} ORDER BY id", (int(profile_id),)
        ).fetchall()]


def _row(profile_id: int, target_id: int) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT * FROM alert_targets WHERE id=? AND profile_id=?", (int(target_id), int(profile_id))).fetchone()
    if not row:
        raise ValueError("This alert target does not exist")
    return dict(row)


def list_targets(profile_id: int) -> list[dict]:
    return [_public(row) for row in _rows(profile_id)]


def _text(value, limit: int, label: str) -> str:
    text = str(value or "").strip()
    if len(text) > limit or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError(f"{label} is too long or contains characters that are not allowed")
    return text


def _validated(data: dict, old: dict | None) -> dict:
    kind = str(data.get("kind") or (old or {}).get("kind") or "")
    if kind not in KINDS:
        raise ValueError("Unknown kind of alert target")
    rules = KINDS[kind]
    old = old if old and old["kind"] == kind else None
    url, secret = _text(data.get("url"), 2000, "Address"), _text(data.get("secret"), 500, "Token")
    values = {
        "kind": kind, "name": _text(data.get("name"), 80, "Name") or rules["name"],
        "url": (url or (old or {}).get("url") or "") if rules["url"] else "",
        "recipient": _text(data.get("recipient"), 100, "Chat or user key") if rules["recipient"] else "",
        "secret": (secret or (old or {}).get("secret") or "") if rules["secret"] else "",
        "events": [item for item in EVENTS if item in (data.get("events") if isinstance(data.get("events"), list) else [])],
        "enabled": bool(data.get("enabled", True)),
    }
    if not values["events"]:
        raise ValueError("Choose at least one event")
    if old and old.get("secret") and not secret and url and url != old.get("url"):
        # Otherwise somebody who may edit the target could have the stored token sent to an own server.
        raise ValueError("Enter the token again when you change the address")
    if rules["secret"] == "required" and not values["secret"]:
        raise ValueError("A token is required")
    if rules["url"]:
        if not values["url"]:
            raise ValueError("An address is required")
        parsed = urllib.parse.urlsplit(values["url"])
        if kind == "discord" and not (parsed.scheme == "https" and parsed.hostname in {"discord.com", "discordapp.com"} and parsed.path.startswith("/api/webhooks/")):
            raise ValueError("A Discord address starts with https://discord.com/api/webhooks/")
        _check_address(values["url"])
    if kind == "telegram":
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", values["secret"]):
            raise ValueError("This is not a Telegram bot token")
        if not re.fullmatch(r"-?\d+|@[A-Za-z0-9_]{4,}", values["recipient"]):
            raise ValueError("The chat is a number or a channel name that starts with @")
    if kind == "pushover":
        if not re.fullmatch(r"[A-Za-z0-9]{30}", values["secret"]):
            raise ValueError("A Pushover application token has 30 letters and digits")
        if not re.fullmatch(r"[A-Za-z0-9]{30}", values["recipient"]):
            raise ValueError("A Pushover user or group key has 30 letters and digits")
    return values


def _check_address(url: str) -> None:
    try:
        safe_http.validate_url(url, allow_private=ALERTS_ALLOW_PRIVATE)
    except PermissionError:
        raise ValueError("Addresses in a local network are blocked. The administrator can allow them with PYTORRENT_ALERTS_ALLOW_PRIVATE=true") from None


def save_target(profile_id: int, data: dict, user_id: int | None = None, target_id: int | None = None) -> dict:
    values = _validated(data, _row(profile_id, target_id) if target_id else None)
    now = utcnow()
    row = (values["kind"], values["name"], values["url"], values["recipient"], values["secret"], json.dumps(values["events"]), int(values["enabled"]), now)
    with connect() as conn:
        if target_id:
            conn.execute(
                "UPDATE alert_targets SET kind=?,name=?,url=?,recipient=?,secret=?,events_json=?,enabled=?,updated_at=?,last_error='' WHERE id=? AND profile_id=?",
                (*row, int(target_id), int(profile_id)),
            )
        else:
            if conn.execute("SELECT COUNT(*) AS n FROM alert_targets WHERE profile_id=?", (int(profile_id),)).fetchone()["n"] >= MAX_TARGETS:
                raise ValueError(f"A profile can have up to {MAX_TARGETS} alert targets")
            target_id = conn.execute(
                "INSERT INTO alert_targets(kind,name,url,recipient,secret,events_json,enabled,updated_at,profile_id,created_by_user_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (*row, int(profile_id), user_id, now),
            ).lastrowid
    return _public(_row(profile_id, int(target_id)))


def delete_target(profile_id: int, target_id: int) -> None:
    _row(profile_id, target_id)
    with connect() as conn:
        conn.execute("DELETE FROM alert_targets WHERE id=? AND profile_id=?", (int(target_id), int(profile_id)))


# --- Sending -----------------------------------------------------------------

def _request(target: dict, message: dict) -> tuple[str, dict[str, str], bytes]:
    """Return the address, headers and body for one message."""
    kind, text = target["kind"], f"{message['title']}\n{message['text']}".strip()
    headers = {"Content-Type": "application/json", "User-Agent": "pyTorrent"}
    if kind == "discord":
        # Torrent names come from strangers and must not be able to notify a whole server.
        return target["url"], headers, json.dumps({"content": text[:1900], "allowed_mentions": {"parse": []}}).encode()
    if kind == "ntfy":
        headers = {"Content-Type": "text/plain; charset=utf-8", "User-Agent": "pyTorrent", "Title": "pyTorrent"}
        if message["event"] in URGENT_EVENTS:
            headers["Priority"] = "high"
        if target["secret"]:
            headers["Authorization"] = f"Bearer {target['secret']}"
        return target["url"], headers, text.encode()[:3900].decode("utf-8", "ignore").encode()
    if kind == "gotify":
        parsed = urllib.parse.urlsplit(target["url"])
        path = parsed.path.rstrip("/")
        url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path if path.endswith("/message") else f"{path}/message", "", ""))
        return url, {**headers, "X-Gotify-Key": target["secret"]}, json.dumps({"title": message["title"], "message": message["text"] or message["title"], "priority": 5}).encode()
    if kind == "telegram":
        return f"https://api.telegram.org/bot{target['secret']}/sendMessage", headers, json.dumps({"chat_id": target["recipient"], "text": text[:4000], "disable_web_page_preview": True}).encode()
    if kind == "pushover":
        return "https://api.pushover.net/1/messages.json", headers, json.dumps({
            "token": target["secret"], "user": target["recipient"], "title": message["title"][:250],
            "message": (message["text"] or message["title"])[:1024], "priority": 1 if message["event"] in URGENT_EVENTS else 0,
        }).encode()
    body = json.dumps(message).encode()
    if target["secret"]:
        headers["X-PyTorrent-Signature"] = "sha256=" + hmac.new(target["secret"].encode(), body, hashlib.sha256).hexdigest()
    return target["url"], headers, body


def _send(target: dict, message: dict) -> str:
    """Send one message. Returns an empty text or the reason of the failure, without any secret in it."""
    try:
        url, headers, body = _request(target, message)
        status = safe_http.post(url, body, headers=headers, timeout=10, allow_private=ALERTS_ALLOW_PRIVATE)
        if target["kind"] == "pushover" and 400 <= status < 500:
            reason = "the monthly limit is used up" if status == 429 else "check the application token and the user key"
            return f"{PUSHOVER_REFUSED}: {reason} (status {status})"
        return "" if 200 <= status < 300 else f"The service answered with status {status}"
    except PermissionError:
        return "The address is in a local network, which is blocked"
    except (OSError, ValueError) as exc:
        return f"The service could not be reached ({type(exc).__name__})"
    except Exception as exc:
        LOGGER.warning("An alert could not be sent: %s", type(exc).__name__)
        return f"The message could not be sent ({type(exc).__name__})"


def _store_result(target_id: int, error: str) -> None:
    with connect() as conn:
        if error:
            conn.execute("UPDATE alert_targets SET last_error=? WHERE id=?", (error, int(target_id)))
        else:
            conn.execute("UPDATE alert_targets SET last_error='', last_sent_at=? WHERE id=?", (utcnow(), int(target_id)))


def send_test(profile_id: int, target_id: int) -> dict:
    target = _row(profile_id, target_id)
    error = _send(target, _message(profile_id, "test", ["Alerts from this profile will arrive here."], 1))
    _store_result(target_id, error)
    if error:
        raise RuntimeError(error)
    return _public(_row(profile_id, target_id))


def _message(profile_id: int, event: str, lines: list[str], count: int) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT name FROM rtorrent_profiles WHERE id=?", (int(profile_id),)).fetchone()
    name = str(row["name"]) if row else f"profile {profile_id}"
    title = "Test message" if event == "test" else EVENTS[event]
    text = "\n".join(lines) + (f"\n… and {count - len(lines)} more" if count > len(lines) else "")
    return {
        "event": event, "title": f"{name}: {title}{f' ({count})' if count > 1 else ''}", "text": text, "profile": name,
        "profile_id": int(profile_id), "count": count, "items": lines, "time": utcnow(),
    }


# --- Collecting --------------------------------------------------------------

def report(profile_id: int, event: str, lines: list[str]) -> None:
    """Remember an event. Returns at once; the message leaves a few seconds later."""
    global _thread
    profile_id = int(profile_id or 0)
    if not profile_id or event not in EVENTS or not lines:
        return
    with _lock:
        item = _pending.setdefault((profile_id, event), {"lines": [], "count": 0, "due": time.monotonic() + COLLECT_SECONDS})
        item["count"] += len(lines)
        item["lines"].extend(" ".join(str(line).split())[:300] for line in lines[:MAX_LINES - len(item["lines"])] if len(item["lines"]) < MAX_LINES)
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_run, name="pytorrent-alerts", daemon=True)
            _thread.start()
        _lock.notify()


def report_log_entries(entries: list[tuple]) -> None:
    """Report the log entries that are events. The columns are those of operation_logs._entry()."""
    found: dict[tuple[int, str], list[str]] = {}
    for entry in entries:
        event = LOG_EVENTS.get(entry[2])
        if event and entry[1]:
            found.setdefault((entry[1], event), []).append(entry[6] if event == "completed" and entry[6] else entry[8])
    for (profile_id, event), lines in found.items():
        report(profile_id, event, lines)


def _collect(now: float) -> None:
    """Turn events that waited long enough into deliveries."""
    with _lock:
        ready = [(key, _pending.pop(key)) for key in [key for key, item in _pending.items() if item["due"] <= now]]
    for (profile_id, event), item in ready:
        targets = [row for row in _rows(profile_id, only_enabled=True) if event in _events(row["events_json"])]
        if not targets:
            continue
        message = _message(profile_id, event, item["lines"], item["count"])
        _deliveries.extend({"profile_id": profile_id, "target_id": row["id"], "message": message, "due": now, "attempt": 0} for row in targets)
    del _deliveries[:-MAX_WAITING]


def _deliver(now: float) -> None:
    for item in [item for item in _deliveries if item["due"] <= now]:
        _deliveries.remove(item)
        try:
            # Read again: the target may have been changed or deleted while the message waited.
            target = _row(item["profile_id"], item["target_id"])
        except ValueError:
            continue
        if not target["enabled"]:
            continue
        error = _send(target, item["message"])
        _store_result(target["id"], error)
        if error and not error.startswith(PUSHOVER_REFUSED) and item["attempt"] < len(RETRY_SECONDS):
            _deliveries.append({**item, "attempt": item["attempt"] + 1, "due": time.monotonic() + RETRY_SECONDS[item["attempt"]]})


def _run() -> None:
    while True:
        with _lock:
            times = [item["due"] for item in _pending.values()] + [item["due"] for item in _deliveries]
            _lock.wait(max(0.05, min(times) - time.monotonic()) if times else None)
        try:
            _collect(time.monotonic())
            _deliver(time.monotonic())
        except Exception:
            LOGGER.exception("Alerts could not be processed")
            time.sleep(5)
