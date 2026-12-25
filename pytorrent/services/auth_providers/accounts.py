from __future__ import annotations

import hashlib
from typing import Any

from .identity import ExternalIdentity


def _account_username(conn, name: str, provider: str, subject: str) -> str:
    if not conn.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
        return name
    fingerprint = hashlib.sha256(f"{provider}:{subject}".encode("utf-8")).hexdigest()[:10]
    suffix = f"-{provider}-{fingerprint}"
    candidate = f"{name[:80 - len(suffix)]}{suffix}"
    if conn.execute("SELECT 1 FROM users WHERE username=?", (candidate,)).fetchone():
        raise ValueError("External account username collision")
    return candidate


def _account_for_identity(conn, identity: ExternalIdentity) -> dict[str, Any] | None:
    return conn.execute(
        """SELECT users.* FROM users
           JOIN user_external_identities AS identities ON identities.user_id=users.id
           WHERE identities.provider=? AND identities.subject=?""",
        (identity.provider, identity.subject),
    ).fetchone()


def _bind_identity(conn, user_id: int, identity: ExternalIdentity, now: str) -> None:
    conn.execute(
        """INSERT INTO user_external_identities(provider,subject,user_id,created_at,updated_at)
           VALUES(?,?,?,?,?)""",
        (identity.provider, identity.subject, user_id, now, now),
    )


def _can_bind(conn, user: dict[str, Any], provider: str, *, link_existing: bool) -> bool:
    bindings = conn.execute(
        "SELECT provider FROM user_external_identities WHERE user_id=?",
        (int(user["id"]),),
    ).fetchall()
    if any(binding["provider"] == provider for binding in bindings):
        return False
    if bindings:
        return link_existing
    if str(user.get("username") or "").lower() in {"admin", "default"}:
        return False
    return not user.get("password_hash")


def _grant_default_permissions(conn, user_id: int, now: str, role: str, permission: str) -> None:
    if permission == "none" or role == "admin":
        return
    conn.execute(
        """INSERT OR IGNORE INTO user_profile_permissions
           (user_id,profile_id,access_level,created_at,updated_at) VALUES(?,?,?,?,?)""",
        (user_id, 0, permission, now, now),
    )


def _sync_auto_created_user(conn, user: dict[str, Any], now: str, identity: ExternalIdentity, *, auto_create: bool, role: str, permission: str) -> None:
    if not auto_create or user.get("password_hash"):
        return
    if user.get("external_auth_provider") != identity.provider:
        return
    user_id = int(user["id"])
    if user.get("role") != role:
        conn.execute("UPDATE users SET role=?, updated_at=? WHERE id=?", (role, now, user_id))
    # This runs on every request, so the database is written only when something differs.
    current = {
        (int(row["profile_id"]), row["access_level"])
        for row in conn.execute("SELECT profile_id, access_level FROM user_profile_permissions WHERE user_id=?", (user_id,)).fetchall()
    }
    if role == "admin" or permission == "none":
        if not current:
            return
        conn.execute("DELETE FROM user_profile_permissions WHERE user_id=?", (user_id,))
        return
    if (0, permission) in current:
        return
    conn.execute(
        """INSERT OR REPLACE INTO user_profile_permissions
           (user_id,profile_id,access_level,created_at,updated_at) VALUES(?,?,?,?,?)""",
        (user_id, 0, permission, now, now),
    )


def resolve_account(
    conn,
    identity: ExternalIdentity,
    now: str,
    *,
    auto_create: bool,
    link_existing: bool,
    role: str,
    permission: str,
) -> dict[str, Any] | None:
    user = _account_for_identity(conn, identity)
    if not user:
        candidate = conn.execute("SELECT * FROM users WHERE username=?", (identity.username,)).fetchone()
        if candidate and _can_bind(conn, candidate, identity.provider, link_existing=link_existing):
            _bind_identity(conn, int(candidate["id"]), identity, now)
            user = candidate
        elif auto_create:
            name = _account_username(conn, identity.username, identity.provider, identity.subject)
            cur = conn.execute(
                """INSERT INTO users
                   (username,password_hash,email,display_name,external_auth_provider,external_subject,role,is_active,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (name, None, identity.email, identity.display_name, identity.provider,
                 identity.subject, role, 1, now, now),
            )
            user_id = int(cur.lastrowid)
            _bind_identity(conn, user_id, identity, now)
            _grant_default_permissions(conn, user_id, now, role, permission)
            user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if user:
        user_id = int(user["id"])
        if (identity.email and not user.get("email")) or (identity.display_name and not user.get("display_name")):
            conn.execute(
                """UPDATE users SET email=COALESCE(NULLIF(email,''),?),
                   display_name=COALESCE(NULLIF(display_name,''),?), updated_at=? WHERE id=?""",
                (identity.email, identity.display_name, now, user_id),
            )
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if user:
            _sync_auto_created_user(conn, user, now, identity, auto_create=auto_create, role=role, permission=permission)
            user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return user
