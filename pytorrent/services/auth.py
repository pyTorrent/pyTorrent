from __future__ import annotations
from typing import Any
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import threading
import time
from urllib.parse import urlparse
from flask import abort, g, has_request_context, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from ..config import (
    ADMIN_PASSWORD,
    AUTH_PROXY_TRUSTED_IPS,
    DB_PATH,
    AUTH_ENABLE,
    AUTH_PROVIDER,
    AUTH_PROXY_AUTO_CREATE,
    AUTH_PROXY_LINK_EXISTING_USERS,
    AUTH_PROXY_AUTO_CREATE_PERMISSION,
    AUTH_PROXY_AUTO_CREATE_ROLE,
    AUTH_PROXY_USER_HEADER,
    API_ALLOWED_ORIGINS,
    AUTH_BYPASS_IPS,
    AUTH_BYPASS_HOSTS,
    AUTH_BYPASS_ADDRESSES,
    AUTH_BYPASS_USER,
    METRICS_PATH,
)
from ..db import connect, default_user_id, utcnow
from .deletion import purge_user
from .auth_providers import PROVIDERS, extract_identity
from .auth_providers.accounts import resolve_account

LOGGER = logging.getLogger(__name__)

PUBLIC_ENDPOINTS = {"main.login", "main.logout", "api.auth_login", "api.auth_me", "static"}
RTORRENT_WRITE_PREFIXES = (
    "/api/torrents/",
    "/api/speed/limits",
    "/api/labels",
    "/api/ratio-groups",
    "/api/rss",
    "/api/smart-queue",
    "/api/automations",
    "/api/download-planner",
    "/api/poller/settings",
    "/api/operation-logs",
    "/api/jobs",
    "/api/cleanup",
    "/api/alerts",
)
RTORRENT_CONFIG_PREFIXES = ("/api/rtorrent-config",)
PROFILE_READ_PREFIXES = (
    "/api/torrents",
    "/api/torrent-stats",
    "/api/system/status",
    "/api/app/status",
    "/api/connection/diagnostics",
    "/api/connection/activity",
    "/api/port-check",
    "/api/path",
    "/api/labels",
    "/api/ratio-groups",
    "/api/rss",
    "/api/rtorrent-config",
    "/api/smart-queue",
    "/api/traffic/history",
    "/api/automations",
    "/api/download-planner",
    "/api/poller/settings",
    "/api/operation-logs",
    "/api/alerts",
)


# POST is sometimes used for read-only calculations/download link creation. These endpoints
# stay available to read-only profile users; every real mutation remains write-protected.
PROFILE_READONLY_POST_PATHS = {
    "/api/torrents/preview",
    "/api/torrents/space-check",
    "/api/torrents/torrent-files.zip/link",
    "/api/torrents/torrent-files.zip",
    "/api/smart-queue/dry-run",
    "/api/rtorrent-config/generate",
}


def is_readonly_profile_post(path: str) -> bool:
    clean = str(path or "").split("?", 1)[0]
    if clean in PROFILE_READONLY_POST_PATHS:
        return True
    # File download-link creation and legacy POST ZIP streaming are read-only operations.
    if re.fullmatch(r"/api/torrents/[^/]+/files/(?:\d+/)?download-link", clean):
        return True
    if re.fullmatch(r"/api/torrents/[^/]+/files/download\.zip(?:/link)?", clean):
        return True
    return False


def request_requires_profile_write(path: str | None = None, method: str | None = None) -> bool:
    clean = str(path if path is not None else request.path)
    verb = str(method if method is not None else request.method).upper()
    if verb in {"GET", "HEAD", "OPTIONS"}:
        return False
    if verb == "POST" and is_readonly_profile_post(clean):
        return False
    return clean.startswith(RTORRENT_CONFIG_PREFIXES) or clean.startswith(RTORRENT_WRITE_PREFIXES)


def enabled() -> bool:
    return bool(AUTH_ENABLE)


def provider() -> str:
    return AUTH_PROVIDER if AUTH_PROVIDER == "local" or AUTH_PROVIDER in PROVIDERS else "local"


def uses_external_provider() -> bool:
    return enabled() and provider() in PROVIDERS


def external_auth_summary() -> dict[str, Any]:
    # Note: Exposes safe auth-mode facts for the Users panel without leaking secrets.
    return {
        "enabled": enabled(),
        "provider": provider(),
        "external": uses_external_provider(),
        "auto_create": bool(AUTH_PROXY_AUTO_CREATE) if uses_external_provider() else False,
        "link_existing_users": bool(AUTH_PROXY_LINK_EXISTING_USERS) if uses_external_provider() else False,
        "auto_create_role": AUTH_PROXY_AUTO_CREATE_ROLE,
        "auto_create_permission": AUTH_PROXY_AUTO_CREATE_PERMISSION,
        "bypass_enabled": bool(AUTH_BYPASS_ADDRESSES),
        "bypass_addresses": sorted(AUTH_BYPASS_ADDRESSES),
        "bypass_user": AUTH_BYPASS_USER,
        "password_editable": not uses_external_provider(),
    }


def password_hash(password: str) -> str:
    return generate_password_hash(password or "")


def _session_stamp(stored_hash: str | None) -> str:
    """Fingerprint of the current password; sessions made with an older password do not match it."""
    return hashlib.sha256(f"session:{stored_hash or ''}".encode("utf-8")).hexdigest()[:24]


def _session_user_id() -> int:
    """Return the user of a local login session that is still valid."""
    try:
        user_id = int(session.get("user_id") or 0)
    except (TypeError, ValueError):
        return 0
    if not user_id:
        return 0
    checked = getattr(g, "session_checked", None)
    if checked is None or checked[0] != user_id:
        with connect() as conn:
            row = conn.execute("SELECT password_hash,is_active FROM users WHERE id=?", (user_id,)).fetchone()
        valid = bool(row and int(row.get("is_active") or 0) and hmac.compare_digest(str(session.get("stamp") or ""), _session_stamp(row.get("password_hash"))))
        checked = g.session_checked = (user_id, valid)
    return user_id if checked[1] else 0


class LoginThrottled(PermissionError):
    """Too many failed logins; try again later."""


class _LoginThrottle:
    """Slow down password guessing without letting anybody lock an account for long."""

    FREE_ATTEMPTS = 5
    MAX_DELAY = 300.0
    FORGET_AFTER = 1800.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}

    @staticmethod
    def _keys(address: str, username: str) -> list[tuple[str, int]]:
        # Many users can share one address, so an address alone gets more attempts.
        return [(f"user:{address}:{username.lower()[:80]}", 1), (f"address:{address}", 4)]

    def wait_seconds(self, address: str, username: str) -> int:
        now = time.monotonic()
        wait = 0.0
        with self._lock:
            for key, factor in self._keys(address, username):
                count, last = self._failures.get(key, (0, 0.0))
                over = count - self.FREE_ATTEMPTS * factor
                if over >= 0:
                    wait = max(wait, last + min(self.MAX_DELAY, 5.0 * 2 ** min(over, 10)) - now)
        return max(0, int(wait + 0.999))

    def failed(self, address: str, username: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._failures) > 2000:
                self._failures = {key: item for key, item in self._failures.items() if now - item[1] < self.FORGET_AFTER}
            for key, _factor in self._keys(address, username):
                count, last = self._failures.get(key, (0, now))
                self._failures[key] = ((count if now - last < self.FORGET_AFTER else 0) + 1, now)

    def succeeded(self, address: str, username: str) -> None:
        with self._lock:
            for key, _factor in self._keys(address, username):
                self._failures.pop(key, None)


login_throttle = _LoginThrottle()
# Checked for unknown users too, so the answer time does not tell which accounts exist.
_UNKNOWN_USER_HASH = generate_password_hash(secrets.token_urlsafe(16))


def _bypass_address_matches(remote_addr: str) -> bool:
    """Match a trusted client IP/CIDR without consulting client-controlled HTTP host data."""
    # Note: request.remote_addr is proxy-adjusted only when ProxyFix is explicitly configured; new PYTORRENT_AUTH_BYPASS_IPS values accept IP/CIDR only.
    clean = str(remote_addr or "").strip()
    if not clean:
        return False
    try:
        client_ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    entries = [(entry, False) for entry in AUTH_BYPASS_IPS] + [(entry, True) for entry in AUTH_BYPASS_HOSTS]
    for entry, legacy in entries:
        candidate = str(entry or "").strip()
        if not candidate:
            continue
        # The old variable historically documented IP:port; tolerate that syntax only for migration compatibility.
        if legacy and candidate.startswith("[") and "]" in candidate:
            candidate = candidate[1:candidate.index("]")]
        elif legacy and candidate.count(":") == 1 and "/" not in candidate:
            host, maybe_port = candidate.rsplit(":", 1)
            if maybe_port.isdigit():
                candidate = host
        try:
            if "/" in candidate:
                if client_ip in ipaddress.ip_network(candidate, strict=False):
                    return True
            elif client_ip == ipaddress.ip_address(candidate):
                return True
        except ValueError:
            continue
    return False

def bypass_user_id() -> int:
    """Return the exact configured active user id used for trusted auth-bypass requests."""
    # Note: Bypass fails closed when the configured account is missing or inactive; it never silently falls back to another account.
    username = str(AUTH_BYPASS_USER or "admin").strip() or "admin"
    with connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE username=? AND is_active=1", (username,)).fetchone()
        return int(row["id"]) if row else 0


def auth_bypassed_request() -> bool:
    """Allow configured auth bypass only for trusted network addresses and an active configured user."""
    # Note: Host and forwarded headers are never interpreted here; trusted-proxy handling belongs to configured ProxyFix.
    if not enabled() or not AUTH_BYPASS_ADDRESSES or not has_request_context():
        return False
    if not _bypass_address_matches(request.remote_addr or ""):
        return False
    user_id = bypass_user_id()
    if not user_id:
        return False
    g.auth_bypass_user_id = user_id
    return True

def current_user_id() -> int:
    if not enabled():
        return default_user_id()
    if not has_request_context():
        return 0
    if auth_bypassed_request():
        return int(getattr(g, "auth_bypass_user_id", 0) or 0)
    api_user_id = getattr(g, "api_user_id", None)
    if api_user_id:
        return int(api_user_id)
    external_user_id = getattr(g, "external_user_id", None)
    if external_user_id:
        return int(external_user_id)
    if uses_external_provider():
        return 0
    return _session_user_id()


def current_user() -> dict[str, Any] | None:
    uid = current_user_id()
    if not uid:
        return None
    with connect() as conn:
        return conn.execute(
            "SELECT id, username, email, display_name, external_auth_provider, external_subject, role, is_active, created_at, updated_at FROM users WHERE id=?",
            (uid,),
        ).fetchone()


def is_admin(user: dict[str, Any] | None = None) -> bool:
    if not enabled():
        return True
    user = user or current_user()
    return bool(user and user.get("role") == "admin" and int(user.get("is_active") or 0))



def can_access_profile(profile_id: int | None, user_id: int | None = None) -> bool:
    if not enabled():
        return True
    uid = user_id or current_user_id()
    if not uid:
        return False
    with connect() as conn:
        user = conn.execute("SELECT role, is_active FROM users WHERE id=?", (uid,)).fetchone()
        if not user or not int(user.get("is_active") or 0):
            return False
        if user.get("role") == "admin":
            return True
        pid = int(profile_id or 0)
        row = conn.execute(
            "SELECT 1 FROM user_profile_permissions WHERE user_id=? AND (profile_id=0 OR profile_id=?) LIMIT 1",
            (uid, pid),
        ).fetchone()
        return bool(row)


def can_write_profile(profile_id: int | None, user_id: int | None = None) -> bool:
    if not enabled():
        return True
    uid = user_id or current_user_id()
    if not uid:
        return False
    with connect() as conn:
        user = conn.execute("SELECT role, is_active FROM users WHERE id=?", (uid,)).fetchone()
        if not user or not int(user.get("is_active") or 0):
            return False
        if user.get("role") == "admin":
            return True
        pid = int(profile_id or 0)
        row = conn.execute(
            "SELECT access_level FROM user_profile_permissions WHERE user_id=? AND (profile_id=0 OR profile_id=?) ORDER BY profile_id DESC LIMIT 1",
            (uid, pid),
        ).fetchone()
        return bool(row and row.get("access_level") == "full")


def visible_profile_ids(user_id: int | None = None) -> set[int] | None:
    if not enabled():
        return None
    uid = user_id or current_user_id()
    if not uid:
        return set()
    with connect() as conn:
        user = conn.execute("SELECT role, is_active FROM users WHERE id=?", (uid,)).fetchone()
        if not user or not int(user.get("is_active") or 0):
            return set()
        if user.get("role") == "admin":
            return None
        rows = conn.execute("SELECT profile_id FROM user_profile_permissions WHERE user_id=?", (uid,)).fetchall()
    if any(int(row.get("profile_id") or 0) == 0 for row in rows):
        return None
    return {int(row.get("profile_id") or 0) for row in rows}



def _origin_key(value: str) -> str:
    parsed = urlparse(str(value or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _request_origin() -> str:
    return _origin_key(f"{request.scheme}://{request.host}")


def same_origin_request() -> bool:
    """Return False only when an unsafe API request clearly comes from an untrusted origin.

    A browser always says where a cross-site POST comes from, so requests without
    any of these headers are scripts and API clients. A page cannot set
    X-Forwarded-Host on a cross-site request, which makes it safe to compare here
    even when pyTorrent does not trust the proxy headers otherwise.
    """
    if request.headers.get("Sec-Fetch-Site") == "same-origin":
        return True
    origin = request.headers.get("Origin") or request.headers.get("Referer")
    if not origin:
        return request.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"}
    try:
        source_origin = _origin_key(origin)
        if not source_origin:
            return False
        if source_origin == _request_origin():
            return True
        # Behind a TLS proxy the scheme seen here is http, although the page was loaded over https.
        hosts = {request.host.lower()} | {item.strip().lower() for item in (request.headers.get("X-Forwarded-Host") or "").split(",") if item.strip()}
        if source_origin.split("://", 1)[1] in hosts:
            return True
        return source_origin in set(API_ALLOWED_ORIGINS)
    except Exception:
        return False


def writable_profile_ids(user_id: int | None = None) -> set[int] | None:
    if not enabled():
        return None
    uid = user_id or current_user_id()
    if not uid:
        return set()
    with connect() as conn:
        user = conn.execute("SELECT role, is_active FROM users WHERE id=?", (uid,)).fetchone()
        if not user or not int(user.get("is_active") or 0):
            return set()
        if user.get("role") == "admin":
            return None
        levels = {int(row["profile_id"] or 0): row["access_level"] == "full" for row in conn.execute("SELECT profile_id,access_level FROM user_profile_permissions WHERE user_id=?", (uid,)).fetchall()}
        # The same rule as in can_write_profile(): the entry of a profile wins over the entry for all profiles.
        known = [int(row["id"]) for row in conn.execute("SELECT id FROM rtorrent_profiles").fetchall()] if 0 in levels else [pid for pid in levels]
    return {pid for pid in known if levels.get(pid, levels.get(0, False))}


def user_is_admin(user_id: int | None) -> bool:
    """Like is_admin(), for work that runs outside the request of that user."""
    if not enabled():
        return True
    with connect() as conn:
        row = conn.execute("SELECT role,is_active FROM users WHERE id=?", (int(user_id or 0),)).fetchone()
    return bool(row and row.get("role") == "admin" and int(row.get("is_active") or 0))


def login_snapshot() -> tuple[int, str]:
    """Describe the login of this request, so a lasting connection can be checked later."""
    user_id = current_user_id()
    local = enabled() and not uses_external_provider() and not auth_bypassed_request() and not getattr(g, "api_user_id", None)
    return user_id, str(session.get("stamp") or "") if local else ""


def login_still_valid(snapshot: tuple[int, str], profile_id: int) -> bool:
    """Return False after a password change, a block of the account or the loss of the profile."""
    user_id, stamp = snapshot
    if not enabled():
        return True
    with connect() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=? AND is_active=1", (int(user_id or 0),)).fetchone()
    if not row or (stamp and not hmac.compare_digest(stamp, _session_stamp(row.get("password_hash")))):
        return False
    return can_access_profile(profile_id, user_id)


def require_admin() -> None:
    if enabled() and not is_admin():
        raise PermissionError("Administrator permission is required")


def require_profile_write(profile_id: int | None) -> None:
    if enabled() and not can_write_profile(profile_id):
        raise PermissionError("Read-only profile access")


def public_profile(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a profile for the browser. The SCGI address gives full control over rTorrent, so only admins see it."""
    if not profile or is_admin():
        return profile
    return {**profile, "scgi_url": ""}


def capabilities(profile_id: int | None = None, user_id: int | None = None) -> dict[str, bool]:
    """Return backend-owned authorization capabilities for UI hints and API clients."""
    # Note: These flags mirror backend guards; JavaScript may hide controls but never grants authority from them.
    uid = int(user_id or current_user_id() or 0)
    can_admin = user_is_admin(uid)
    can_read = bool(profile_id and can_access_profile(profile_id, uid)) if profile_id else False
    can_write = bool(profile_id and can_write_profile(profile_id, uid)) if profile_id else False
    return {
        "can_read": can_read,
        "can_write": can_write,
        "can_admin": bool(can_admin),
        "manage_profiles": bool(can_admin),
        "manage_users": bool(can_admin),
        "manage_job_scheduling": bool(can_admin),
        "manage_app_backups": bool(can_admin),
        "manage_api_tokens": bool(can_admin or uid == current_user_id()),
        "manage_profile_backup": can_write,
        "manage_operation_logs": can_write,
    }


def check_password(username: str, password: str) -> dict[str, Any] | None:
    """Return the local user of a correct login. Failed logins are counted and slowed down."""
    if uses_external_provider():
        return None
    name, address = str(username or "").strip(), str(request.remote_addr or "")
    wait = login_throttle.wait_seconds(address, name)
    if wait:
        raise LoginThrottled(f"Too many failed logins. Try again in {wait} s.")
    with connect() as conn:
        user = conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
    stored = str((user or {}).get("password_hash") or "")
    matches = check_password_hash(stored or _UNKNOWN_USER_HASH, password or "")
    if not user or not stored or not matches or not int(user.get("is_active") or 0):
        login_throttle.failed(address, name)
        LOGGER.warning("Failed login for %r from %s", name[:80], address)
        return None
    login_throttle.succeeded(address, name)
    return user


def login_user(username: str, password: str) -> dict[str, Any] | None:
    if not enabled():
        return {"id": default_user_id(), "username": "default", "role": "admin", "is_active": 1}
    user = check_password(username, password)
    if not user:
        return None
    session.clear()
    session["stamp"] = _session_stamp(user["password_hash"])
    g.session_checked = None
    session["user_id"] = int(user["id"])
    session["username"] = user["username"]
    session["role"] = user.get("role") or "user"
    return current_user()




def _header_sender_trusted() -> bool:
    """Return True when the login headers were sent by the configured reverse proxy."""
    if not AUTH_PROXY_TRUSTED_IPS:
        return True
    # ProxyFix replaces REMOTE_ADDR with the browser address, but here the direct peer matters.
    original = request.environ.get("werkzeug.proxy_fix.orig") or {}
    try:
        peer = ipaddress.ip_address(str(original.get("REMOTE_ADDR") or request.environ.get("REMOTE_ADDR") or ""))
    except ValueError:
        return False
    for entry in AUTH_PROXY_TRUSTED_IPS:
        try:
            if peer in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def _external_identity_from_headers():
    if not _header_sender_trusted():
        return None
    return extract_identity(provider(), request.headers, AUTH_PROXY_USER_HEADER)


def authenticate_external_user() -> dict[str, Any] | None:
    if not uses_external_provider():
        return None
    identity = _external_identity_from_headers()
    if not identity:
        return None
    with connect() as conn:
        user = resolve_account(
            conn,
            identity,
            utcnow(),
            auto_create=AUTH_PROXY_AUTO_CREATE,
            link_existing=AUTH_PROXY_LINK_EXISTING_USERS,
            role=AUTH_PROXY_AUTO_CREATE_ROLE,
            permission=AUTH_PROXY_AUTO_CREATE_PERMISSION,
        )
    if not user or not int(user.get("is_active") or 0):
        return None
    g.external_user_id = int(user["id"])
    known = {"user_id": int(user["id"]), "username": user.get("username"), "role": user.get("role") or "user"}
    if any(session.get(key) != value for key, value in known.items()):
        # This runs for every request; without a change there is no need for a new cookie in every answer.
        session.update(known)
    return _public_user(user)


def ensure_request_user() -> int:
    # Note: Socket.IO events do not go through Flask before_request like normal REST calls,
    # so external proxy auth must be resolved explicitly during the Socket.IO handshake/events.
    if not enabled():
        return default_user_id()
    if auth_bypassed_request():
        return int(getattr(g, "auth_bypass_user_id", 0) or 0)
    uid = current_user_id()
    if uid:
        return uid
    if uses_external_provider():
        authenticate_external_user()
    return current_user_id()


def logout_user() -> None:
    session.clear()


def _announce_admin_password(password: str) -> None:
    """Leave the generated password where only the owner of the installation can read it."""
    target = DB_PATH.parent / "initial_admin_password.txt"
    target.touch(mode=0o600)
    target.chmod(0o600)
    target.write_text(f"user: admin\npassword: {password}\n", encoding="utf-8")
    LOGGER.warning("Created the account 'admin'. Its password is in %s. Change it after the first login and delete the file.", target)


def ensure_admin_user() -> None:
    if not enabled():
        return
    now = utcnow()
    with connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()
        if not row:
            password = ADMIN_PASSWORD or secrets.token_urlsafe(12)
            conn.execute(
                "INSERT INTO users(username,password_hash,role,is_active,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                ("admin", password_hash(password), "admin", 1, now, now),
            )
            if not ADMIN_PASSWORD and not uses_external_provider():
                _announce_admin_password(password)
        else:
            conn.execute("UPDATE users SET role='admin', is_active=1, updated_at=? WHERE username='admin'", (now,))


def list_users() -> list[dict[str, Any]]:
    require_admin()
    with connect() as conn:
        users = conn.execute(
            "SELECT id, username, email, display_name, external_auth_provider, external_subject, role, is_active, created_at, updated_at FROM users ORDER BY username COLLATE NOCASE"
        ).fetchall()
        perms = conn.execute(
            "SELECT user_id, profile_id, access_level FROM user_profile_permissions ORDER BY user_id, profile_id"
        ).fetchall()
        token_counts = conn.execute(
            "SELECT user_id, COUNT(*) AS token_count FROM api_tokens WHERE revoked_at IS NULL GROUP BY user_id"
        ).fetchall()
        identities = conn.execute(
            "SELECT user_id, provider FROM user_external_identities ORDER BY provider"
        ).fetchall()
    by_token_user = {int(row["user_id"]): int(row.get("token_count") or 0) for row in token_counts}
    by_external_user: dict[int, list[str]] = {}
    for identity in identities:
        by_external_user.setdefault(int(identity["user_id"]), []).append(identity["provider"])
    by_user: dict[int, list[dict[str, Any]]] = {}
    for perm in perms:
        by_user.setdefault(int(perm["user_id"]), []).append({
            "profile_id": int(perm.get("profile_id") or 0),
            "access_level": perm.get("access_level") or "ro",
        })
    for user in users:
        user["permissions"] = by_user.get(int(user["id"]), [])
        user["api_tokens"] = by_token_user.get(int(user["id"]), 0)
        user["external_providers"] = by_external_user.get(int(user["id"]), [])
    return users


def save_user(data: dict[str, Any], user_id: int | None = None) -> dict[str, Any]:
    require_admin()
    now = utcnow()
    username = str(data.get("username") or "").strip()
    role = "admin" if data.get("role") == "admin" else "user"
    is_active = 1 if data.get("is_active", True) else 0
    password_editable = not uses_external_provider()
    if not username:
        raise ValueError("Username is required")
    with connect() as conn:
        if user_id:
            row = conn.execute("SELECT id,username,role,is_active FROM users WHERE id=?", (user_id,)).fetchone()
            if not row:
                raise ValueError("User does not exist")
            existing_username = str(row.get("username") or "").strip()
            built_in = existing_username.lower() in {"default", "admin"}
            if built_in and username.lower() != existing_username.lower():
                raise ValueError("Cannot rename built-in user")
            if built_in and (role != "admin" or not is_active):
                raise ValueError("Cannot disable or demote built-in administrator")
            if row.get("role") == "admin" and int(row.get("is_active") or 0) and (role != "admin" or not is_active):
                other = conn.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE id<>? AND role='admin' AND is_active=1",
                    (int(user_id),),
                ).fetchone()
                if int((other or {}).get("n") or 0) == 0:
                    raise ValueError("Cannot disable or demote the last active administrator")
            conn.execute(
                "UPDATE users SET username=?, email=?, display_name=?, role=?, is_active=?, updated_at=? WHERE id=?",
                (username, str(data.get("email") or "").strip() or None, str(data.get("display_name") or "").strip() or None, role, is_active, now, user_id),
            )
        else:
            if password_editable and not data.get("password"):
                raise ValueError("Password is required for a new user")
            initial_password_hash = password_hash(str(data.get("password"))) if password_editable else None
            # Note: Externally authenticated users are passwordless in pyTorrent; credentials stay with the auth provider.
            cur = conn.execute(
                "INSERT INTO users(username,password_hash,email,display_name,role,is_active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (username, initial_password_hash, str(data.get("email") or "").strip() or None, str(data.get("display_name") or "").strip() or None, role, is_active, now, now),
            )
            user_id = int(cur.lastrowid)
        if data.get("password") and password_editable:
            # Note: Password changes are intentionally disabled for external auth providers.
            new_hash = password_hash(str(data.get("password")))
            conn.execute("UPDATE users SET password_hash=?, updated_at=? WHERE id=?", (new_hash, now, user_id))
            if has_request_context() and int(session.get("user_id") or 0) == int(user_id):
                # Changing the password ends every other session of the account, but not this one.
                session["stamp"] = _session_stamp(new_hash)
        if role != "admin":
            conn.execute("DELETE FROM user_profile_permissions WHERE user_id=?", (user_id,))
            for item in data.get("permissions") or []:
                profile_id = int(item.get("profile_id") or 0)
                access = "full" if item.get("access_level") == "full" else "ro"
                conn.execute(
                    "INSERT OR REPLACE INTO user_profile_permissions(user_id,profile_id,access_level,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (user_id, profile_id, access, now, now),
                )
        else:
            conn.execute("DELETE FROM user_profile_permissions WHERE user_id=?", (user_id,))
        return conn.execute("SELECT id, username, email, display_name, external_auth_provider, external_subject, role, is_active, created_at, updated_at FROM users WHERE id=?", (user_id,)).fetchone()


def delete_user(user_id: int) -> dict[str, object]:
    require_admin()
    uid = int(user_id or 0)
    if uid == current_user_id():
        raise ValueError("Cannot delete current user")
    if uid == default_user_id():
        # Note: The built-in fallback account must stay in the database for auth-disabled and recovery flows.
        raise ValueError("Cannot delete the default user")
    with connect() as conn:
        row = conn.execute("SELECT username,role,is_active FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            raise ValueError("User does not exist")
        if str(row.get("username") or "").lower() in {"default", "admin"}:
            # Note: Protect bootstrap accounts by name as well as by id.
            raise ValueError("Cannot delete built-in user")
        if row.get("role") == "admin" and int(row.get("is_active") or 0):
            other = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE id<>? AND role='admin' AND is_active=1",
                (uid,),
            ).fetchone()
            if int((other or {}).get("n") or 0) == 0:
                raise ValueError("Cannot delete the last active administrator")
        # Note: Owned profiles are reassigned to the deleting administrator instead of being silently cascaded with the account.
        deleted = purge_user(conn, uid, reassign_profile_owner_to=current_user_id())
    # Note: Ownership reassignment must invalidate the poller profile snapshot too; deleted profiles additionally discard endpoint/runtime caches.
    deleted_profile_ids = [int(profile_id) for profile_id in (deleted.get("deleted_profiles") or [])]
    reassigned_profile_ids = [int(profile_id) for profile_id in (deleted.get("reassigned_profiles") or [])]
    affected_profile_ids = sorted(set(deleted_profile_ids + reassigned_profile_ids))
    if affected_profile_ids:
        from . import poller_control, preferences
        from .websocket import invalidate_poller_profiles_cache
        for profile_id in deleted_profile_ids:
            preferences.clear_profile_connection_runtime(profile_id)
            poller_control.invalidate_settings_cache(profile_id)
        invalidate_poller_profiles_cache()
    return deleted


def _public_user(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "username": row.get("username"),
        "email": row.get("email"),
        "display_name": row.get("display_name"),
        "external_auth_provider": row.get("external_auth_provider"),
        "external_subject": row.get("external_subject"),
        "role": row.get("role") or "user",
        "is_active": int(row.get("is_active") or 0),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _token_response(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "name": row.get("name") or "API token",
        "token_prefix": row.get("token_prefix") or "",
        "last_used_at": row.get("last_used_at"),
        "created_at": row.get("created_at"),
        "revoked_at": row.get("revoked_at"),
    }


def list_api_tokens(user_id: int) -> list[dict[str, Any]]:
    if not enabled():
        return []
    uid = int(user_id or 0)
    if not uid:
        return []
    if not is_admin() and current_user_id() != uid:
        raise PermissionError("You do not have permission to manage API tokens for this user")
    with connect() as conn:
        rows = conn.execute(
            "SELECT id,user_id,name,token_prefix,last_used_at,created_at,updated_at,revoked_at FROM api_tokens WHERE user_id=? AND revoked_at IS NULL ORDER BY created_at DESC",
            (uid,),
        ).fetchall()
    return [_token_response(row) for row in rows]


def _token_hash(token: str) -> str:
    """Tokens are long random strings, so a plain digest is safe and a slow password hash per request is not needed."""
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_api_token(user_id: int, name: str = "API token") -> dict[str, Any]:
    if not enabled():
        raise ValueError("API tokens are available only when authentication is enabled")
    uid = int(user_id or 0)
    if not uid:
        raise ValueError("User is required")
    if not is_admin() and current_user_id() != uid:
        raise PermissionError("You do not have permission to manage API tokens for this user")
    clean_name = str(name or "API token").strip()[:80] or "API token"
    secret = "pt_" + secrets.token_urlsafe(32)
    prefix = secret[:14]
    now = utcnow()
    with connect() as conn:
        user = conn.execute("SELECT id,is_active FROM users WHERE id=?", (uid,)).fetchone()
        if not user or not int(user.get("is_active") or 0):
            raise ValueError("User is inactive or does not exist")
        cur = conn.execute(
            "INSERT INTO api_tokens(user_id,name,token_hash,token_prefix,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (uid, clean_name, _token_hash(secret), prefix, now, now),
        )
        row = conn.execute(
            "SELECT id,user_id,name,token_prefix,last_used_at,created_at,updated_at,revoked_at FROM api_tokens WHERE id=?",
            (int(cur.lastrowid),),
        ).fetchone()
    data = _token_response(row)
    data["token"] = secret
    return data


def revoke_api_token(user_id: int, token_id: int) -> None:
    if not enabled():
        abort(404)
    uid = int(user_id or 0)
    tid = int(token_id or 0)
    if not is_admin() and current_user_id() != uid:
        raise PermissionError("You do not have permission to manage API tokens for this user")
    now = utcnow()
    with connect() as conn:
        row = conn.execute("SELECT revoked_at FROM api_tokens WHERE id=? AND user_id=?", (tid, uid)).fetchone()
        if not row:
            raise ValueError("API token not found")
        if row.get("revoked_at"):
            # Note: DELETE is idempotent; repeated clicks/retries must not turn a completed revoke into an application error.
            return
        conn.execute(
            "UPDATE api_tokens SET revoked_at=?, updated_at=? WHERE id=? AND user_id=?",
            (now, now, tid, uid),
        )


def authenticate_api_token(token: str) -> dict[str, Any] | None:
    if not enabled():
        return None
    raw = str(token or "").strip()
    if not raw:
        return None
    prefix = raw[:14]
    with connect() as conn:
        rows = conn.execute(
            """SELECT t.id AS token_id,t.token_hash,t.last_used_at,t.user_id,u.username,u.role,u.is_active
               FROM api_tokens t JOIN users u ON u.id=t.user_id
               WHERE t.revoked_at IS NULL AND t.token_prefix=?""",
            (prefix,),
        ).fetchall()
        matched = None
        for row in rows:
            stored = str(row.get("token_hash") or "")
            if stored.startswith("sha256:"):
                valid = hmac.compare_digest(stored, _token_hash(raw))
            else:
                valid = check_password_hash(stored, raw)
                if valid:
                    conn.execute("UPDATE api_tokens SET token_hash=? WHERE id=?", (_token_hash(raw), int(row["token_id"])))
            if valid:
                matched = row
                break
        if not matched or not int(matched.get("is_active") or 0):
            return None
        if str(matched.get("last_used_at") or "")[:16] != utcnow()[:16]:
            # Once per minute is enough; a write for every request would block other writers.
            conn.execute("UPDATE api_tokens SET last_used_at=?, updated_at=? WHERE id=?", (utcnow(), utcnow(), int(matched["token_id"])))
    return {"id": int(matched["user_id"]), "token_id": int(matched["token_id"]), "username": matched.get("username"), "role": matched.get("role") or "user", "is_active": 1}


def _request_api_token() -> str:
    header = request.headers.get("Authorization") or ""
    if header.lower().startswith("bearer "):
        return header.split(None, 1)[1].strip()
    # Note: API keys are accepted only in headers so secrets do not leak through URLs, logs, history or referrers.
    return (request.headers.get("X-API-Key") or "").strip()


def _cross_origin_response():
    return jsonify({"ok": False, "error": "Cross-origin API request blocked. Allow the address with PYTORRENT_API_ALLOWED_ORIGINS if it is yours."}), 403


def install_guards(app) -> None:
    if uses_external_provider() and not AUTH_PROXY_TRUSTED_IPS:
        LOGGER.warning("PYTORRENT_AUTH_PROXY_TRUSTED_IPS is empty: anybody who can reach the pyTorrent port directly can log in by sending the user header.")

    @app.before_request
    def _auth_guard():
        unsafe = request.method not in {"GET", "HEAD", "OPTIONS"}
        if request.blueprint == "qbittorrent":
            # This API has its own login, cookie and answers; see routes/qbittorrent.py.
            return None
        if not enabled():
            # Without a login the browser of anybody in the network is the key, so foreign pages must not use it.
            if unsafe and request.path.startswith("/api/") and not same_origin_request():
                return _cross_origin_response()
            return None

        endpoint = request.endpoint or ""
        if endpoint == "static" or endpoint.endswith(".static"):
            return None

        # Note: Metrics use an independent IP ACL / Basic Auth policy and must not be redirected to the UI login page.
        if request.path == METRICS_PATH:
            return None
            
        # Allow unauthenticated health checks for monitoring.
        if request.path == "/api/health" or request.path.startswith("/api/health/"):
            return None
        g.api_token_authenticated = False
        if auth_bypassed_request():
            if unsafe and not same_origin_request():
                return _cross_origin_response()
            return None
        if request.path.startswith("/api/"):
            token_user = authenticate_api_token(_request_api_token())
            if token_user:
                g.api_user_id = int(token_user["id"])
                g.api_token_authenticated = True
        if not getattr(g, "api_user_id", None):
            authenticate_external_user()
        if unsafe and not getattr(g, "api_token_authenticated", False) and not same_origin_request():
            return _cross_origin_response()
        if endpoint in PUBLIC_ENDPOINTS:
            return None
        if not current_user_id():
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            return redirect(url_for("main.login", next=request.full_path if request.query_string else request.path))
        user = current_user()
        if not user or not int(user.get("is_active") or 0):
            logout_user()
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            return redirect(url_for("main.login"))
        if request.path.startswith("/api/auth/users") and not is_admin(user):
            # Note: Non-admins may manage only their own token subresource; user-account administration remains admin-only.
            match = re.fullmatch(r"/api/auth/users/(\d+)/tokens(?:/\d+)?", request.path.rstrip("/"))
            if not match or int(match.group(1)) != int(current_user_id() or 0):
                return jsonify({"ok": False, "error": "Admin only", "code": "admin_required"}), 403
        if request.path.startswith(PROFILE_READ_PREFIXES):
            profile_id = _request_profile_id()
            if profile_id and not can_access_profile(profile_id):
                return jsonify({"ok": False, "error": "Profile access denied"}), 403
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.path.startswith("/api/profiles") and not request.path.endswith("/activate") and not is_admin(user):
                return jsonify({"ok": False, "error": "Admin only"}), 403
            profile_id = _request_profile_id()
            if request_requires_profile_write() and not can_write_profile(profile_id):
                return jsonify({"ok": False, "error": "Read-only profile access", "code": "profile_read_only"}), 403
        return None


def _request_profile_id() -> int | None:
    if request.view_args and request.view_args.get("profile_id"):
        return int(request.view_args["profile_id"])
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    raw_id = request.args.get("profile_id") or request.form.get("profile_id") or payload.get("profile_id")
    if raw_id not in (None, ""):
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            return None
    from . import preferences
    profile = preferences.active_profile()
    if profile:
        return int(profile["id"])
    return 1 if can_access_profile(1) else None
