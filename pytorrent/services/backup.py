from __future__ import annotations
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from ..db import connect, utcnow, default_user_id
from . import auth

LOGGER = logging.getLogger(__name__)

# Note: Application backups are admin-only because they include users, permissions and all profiles.
APP_BACKUP_TABLES = [
    "users", "user_external_identities", "user_profile_permissions", "user_preferences", "profile_preferences", "rtorrent_profiles",
    "disk_monitor_preferences", "profile_speed_limits", "speed_limit_profiles", "labels", "ratio_groups", "rss_feeds", "rss_rules",
    "smart_queue_settings", "smart_queue_exclusions", "automation_rules",
    "rtorrent_config_overrides", "poller_settings", "app_settings", "download_plan_settings", "operation_log_settings", "alert_targets", "qbt_categories", "qbt_torrents",
]

# Note: Profile backups contain profile behavior plus user-specific view preferences for the user creating the backup.
PROFILE_BACKUP_TABLES = [
    "rtorrent_profiles", "profile_preferences", "disk_monitor_preferences", "profile_speed_limits", "labels", "ratio_groups",
    "rss_feeds", "rss_rules", "smart_queue_settings", "smart_queue_exclusions",
    "automation_rules", "rtorrent_config_overrides", "poller_settings", "download_plan_settings", "operation_log_settings",
]

# Scope values:
# - profile: shared profile behavior, visible/restored by profile access.
# - user_profile: personal preferences for the backup creator/restorer.
PROFILE_TABLE_SCOPES = {
    "rtorrent_profiles": "profile_id",
    "profile_preferences": "user_profile",
    "disk_monitor_preferences": "profile",
    "profile_speed_limits": "profile",
    "labels": "profile",
    "ratio_groups": "profile",
    "rss_feeds": "profile",
    "rss_rules": "profile",
    "smart_queue_settings": "profile",
    "smart_queue_exclusions": "profile",
    "automation_rules": "profile",
    "rtorrent_config_overrides": "profile",
    "poller_settings": "profile",
    "download_plan_settings": "profile_singleton",
    "operation_log_settings": "profile_singleton",
}

PROFILE_TABLE_FILTERS = {
    "rtorrent_profiles": "id=?",
    "profile_preferences": "user_id=? AND profile_id=?",
    "disk_monitor_preferences": "profile_id=?",
    "profile_speed_limits": "profile_id=?",
    "labels": "profile_id=?",
    "ratio_groups": "profile_id=?",
    "rss_feeds": "profile_id=?",
    "rss_rules": "profile_id=?",
    "smart_queue_settings": "profile_id=?",
    "smart_queue_exclusions": "profile_id=?",
    "automation_rules": "profile_id=?",
    "rtorrent_config_overrides": "profile_id=?",
    "poller_settings": "profile_id=?",
    "download_plan_settings": "profile_id=?",
    "operation_log_settings": "profile_id=?",
}

DEFAULT_AUTO_BACKUP_SETTINGS = {
    "enabled": False,
    "interval_hours": 24,
    "retention_days": 30,
    "last_run_at": None,
}
BACKUP_PREVIEW_VALUE_LIMIT = 80
BACKUP_PREVIEW_ROW_LIMIT = 3
BACKUP_PREVIEW_SENSITIVE_KEYS = {"password", "password_hash", "token", "token_hash", "api_key", "secret", "url"}
AUTO_BACKUP_SETTINGS_KEY = "backup:auto"
_scheduler_started = False
_scheduler_lock = threading.Lock()


def _is_admin_user(user_id: int | None = None) -> bool:
    if not auth.enabled():
        return True
    uid = user_id or auth.current_user_id()
    if not uid:
        return False
    with connect() as conn:
        row = conn.execute("SELECT role,is_active FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row.get("role") == "admin" and int(row.get("is_active") or 0))


def _require_admin(user_id: int | None = None) -> None:
    if not _is_admin_user(user_id):
        raise PermissionError("Application backups are available only to admins")


def _loads(value: str) -> dict:
    try:
        data = json.loads(value or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _table_columns(conn, table: str) -> set[str]:
    try:
        return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def _table_rows(conn, table: str, where: str | None = None, params: tuple = ()) -> list[dict]:
    # A read error must stop the backup: a table saved as empty would be emptied by a restore.
    sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "")
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _profile_filter_params(table: str, user_id: int, profile_id: int) -> tuple[object, ...]:
    scope = PROFILE_TABLE_SCOPES.get(table)
    if scope in {"profile", "profile_id", "profile_singleton"}:
        return (int(profile_id),)
    return (int(user_id), int(profile_id))


def _user_label(conn, user_id: int | None) -> str:
    if not user_id:
        return "system"
    try:
        row = conn.execute("SELECT display_name, username, email FROM users WHERE id=?", (int(user_id),)).fetchone()
        if row:
            return str(row.get("display_name") or row.get("username") or row.get("email") or f"user {user_id}")
    except Exception:
        pass
    return f"user {user_id}"


def _backup_row_visible(row: dict, user_id: int) -> bool:
    backup_type = str(row.get("backup_type") or "app")
    if backup_type == "app":
        return _is_admin_user(user_id)
    profile_id = int(row.get("profile_id") or 0)
    return bool(profile_id and auth.can_access_profile(profile_id, user_id))


def _backup_row_writable(row: dict, user_id: int) -> bool:
    backup_type = str(row.get("backup_type") or "app")
    if backup_type == "app":
        return _is_admin_user(user_id)
    profile_id = int(row.get("profile_id") or 0)
    return bool(profile_id and auth.can_write_profile(profile_id, user_id))


def _store_backup(user_id: int, name: str, backup_type: str, profile_id: int | None, payload: dict) -> dict:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO app_backups(user_id,name,backup_type,profile_id,payload_json,created_at) VALUES(?,?,?,?,?,?)",
            (user_id, name or f"Backup {payload['created_at']}", backup_type, profile_id, json.dumps(payload), payload["created_at"]),
        )
        backup_id = cur.lastrowid
    return {
        "id": backup_id,
        "name": name,
        "backup_type": backup_type,
        "profile_id": profile_id,
        "created_at": payload["created_at"],
        "automatic": bool(payload.get("automatic")),
        "tables": {k: len(v) for k, v in (payload.get("tables") or {}).items()},
    }


def create_app_backup(name: str, user_id: int | None = None, automatic: bool = False) -> dict:
    user_id = user_id or auth.current_user_id() or default_user_id()
    _require_admin(user_id)
    payload = {"version": 2, "backup_type": "app", "created_at": utcnow(), "automatic": bool(automatic), "tables": {}}
    with connect() as conn:
        for table in APP_BACKUP_TABLES:
            payload["tables"][table] = _table_rows(conn, table)
    return _store_backup(user_id, name, "app", None, payload)


def create_profile_backup(name: str, profile_id: int, user_id: int | None = None, automatic: bool = False, system_execution: bool = False) -> dict:
    user_id = user_id or auth.current_user_id() or default_user_id()
    # Note: Interactive backups require current RW permission; only the internal scheduler may use persisted profile authority.
    if not system_execution and not auth.can_write_profile(profile_id, user_id):
        raise PermissionError("No write access to profile")
    payload = {"version": 2, "backup_type": "profile", "source_profile_id": int(profile_id), "created_at": utcnow(), "automatic": bool(automatic), "tables": {}}
    with connect() as conn:
        for table in PROFILE_BACKUP_TABLES:
            where = PROFILE_TABLE_FILTERS.get(table)
            payload["tables"][table] = _table_rows(conn, table, where, _profile_filter_params(table, user_id, int(profile_id)))
    return _store_backup(user_id, name, "profile", int(profile_id), payload)


def list_backups(user_id: int | None = None, backup_type: str | None = None, profile_id: int | None = None) -> list[dict]:
    user_id = user_id or auth.current_user_id() or default_user_id()
    clauses: list[str] = []
    params: list[object] = []
    if backup_type:
        clauses.append("COALESCE(backup_type,'app')=?")
        params.append(backup_type)
    if profile_id is not None:
        clauses.append("profile_id=?")
        params.append(int(profile_id))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT b.id,b.name,b.user_id,b.created_at,b.payload_json,COALESCE(b.backup_type,'app') AS backup_type,b.profile_id,
                   u.display_name AS owner_display_name,u.username AS owner_username,u.email AS owner_email
            FROM app_backups b
            LEFT JOIN users u ON u.id=b.user_id
            {where}
            ORDER BY b.id DESC
            """,
            tuple(params),
        ).fetchall()
    result = []
    for row in rows:
        if not _backup_row_visible(row, user_id):
            continue
        payload = _loads(row.get("payload_json") or "{}")
        tables = payload.get("tables") or {}
        owner_name = str(row.get("owner_display_name") or row.get("owner_username") or row.get("owner_email") or f"user {row.get('user_id')}")
        result.append({
            "id": row.get("id"),
            "name": row.get("name"),
            "owner_user_id": row.get("user_id"),
            "owner_name": owner_name,
            "created_at": row.get("created_at"),
            "backup_type": row.get("backup_type") or payload.get("backup_type") or "app",
            "profile_id": row.get("profile_id") or payload.get("source_profile_id"),
            "automatic": bool(payload.get("automatic")),
            "tables": {key: len(value or []) for key, value in tables.items()},
        })
    return result

def payload_for_backup(backup_id: int, user_id: int | None = None, require_write: bool = False) -> dict:
    user_id = user_id or auth.current_user_id() or default_user_id()
    with connect() as conn:
        row = conn.execute("SELECT id,user_id,COALESCE(backup_type,'app') AS backup_type,profile_id,payload_json FROM app_backups WHERE id=?", (backup_id,)).fetchone()
    if not row or not (_backup_row_writable(row, user_id) if require_write else _backup_row_visible(row, user_id)):
        raise ValueError("Backup not found")
    payload = json.loads(row["payload_json"] or "{}")
    if not _is_admin_user(user_id):
        for profile in (payload.get("tables") or {}).get("rtorrent_profiles") or []:
            profile["scgi_url"] = ""
    return payload

def _backup_type(payload: dict) -> str:
    return str(payload.get("backup_type") or ("profile" if payload.get("source_profile_id") else "app"))


def _foreign_key_violations(conn) -> list:
    return conn.execute("PRAGMA foreign_key_check").fetchall()


def _prune_non_backup_fk_orphans(conn, protected_tables: set[str]) -> None:
    """Drop stale derived rows that reference parents intentionally replaced by an app restore."""
    # Runtime/API-token tables are intentionally not part of portable application
    # backups. If a restored snapshot removes their parent user/profile, keeping
    # those live rows would create an orphan. Valid rows are preserved.
    for _ in range(8):
        violations = _foreign_key_violations(conn)
        removable = []
        for row in violations:
            table = str(row.get("table") if isinstance(row, dict) else row[0])
            rowid = row.get("rowid") if isinstance(row, dict) else row[1]
            if table not in protected_tables and rowid is not None:
                removable.append((table, rowid))
        if not removable:
            return
        for table, rowid in removable:
            quoted = table.replace('"', '""')
            conn.execute(f'DELETE FROM "{quoted}" WHERE rowid=?', (rowid,))


def _assert_foreign_keys_valid(conn) -> None:
    violations = _foreign_key_violations(conn)
    if not violations:
        return
    sample = []
    for row in violations[:5]:
        table = row.get("table") if isinstance(row, dict) else row[0]
        rowid = row.get("rowid") if isinstance(row, dict) else row[1]
        parent = row.get("parent") if isinstance(row, dict) else row[2]
        sample.append(f"{table}[{rowid}] -> {parent}")
    raise ValueError("Backup contains invalid database references: " + "; ".join(sample))


def _rewrite_app_row_compat(table: str, row: dict) -> dict:
    """Map legacy shared-setting ownership columns into audit metadata during app restore."""
    clean = dict(row)
    legacy_user_id = clean.get("user_id")
    if table in {"disk_monitor_preferences", "download_plan_settings", "operation_log_settings"}:
        if "updated_by_user_id" not in clean:
            clean["updated_by_user_id"] = None if table == "operation_log_settings" and int(legacy_user_id or 0) == 0 else legacy_user_id
        clean.pop("user_id", None)
    elif table in {"labels", "ratio_groups", "automation_rules"}:
        clean.setdefault("created_by_user_id", legacy_user_id)
        clean.setdefault("updated_by_user_id", legacy_user_id)
        clean.pop("user_id", None)
    return clean


def _dedupe_app_shared_rows(table: str, rows: list[dict]) -> list[dict]:
    """Normalize old per-user shared rows before restoring into profile-singleton/shared-name tables."""
    clean_rows = [dict(row) for row in rows]
    if table not in {"disk_monitor_preferences", "download_plan_settings", "operation_log_settings", "labels", "ratio_groups"}:
        return clean_rows
    ordered = sorted(
        clean_rows,
        key=lambda row: (str(row.get("updated_at") or row.get("created_at") or ""), int(row.get("id") or 0)),
        reverse=True,
    )
    if table == "operation_log_settings":
        # Legacy operation-log settings used user_id=0 as the canonical shared row; move those rows ahead of newer per-user fallbacks.
        ordered = sorted(ordered, key=lambda row: 0 if int(row.get("user_id") or 0) == 0 else 1)
    if table in {"disk_monitor_preferences", "download_plan_settings", "operation_log_settings"}:
        chosen: dict[int, dict] = {}
        for row in ordered:
            pid = int(row.get("profile_id") or 0)
            if pid not in chosen:
                chosen[pid] = row
        return list(chosen.values())
    chosen: dict[tuple[int, str], dict] = {}
    for row in ordered:
        key = (int(row.get("profile_id") or 0), str(row.get("name") or "").strip().casefold())
        if key[1] and key not in chosen:
            chosen[key] = row
    return list(chosen.values())


def restore_app_backup(backup_id: int, user_id: int | None = None) -> dict:
    user_id = user_id or auth.current_user_id() or default_user_id()
    _require_admin(user_id)
    payload = payload_for_backup(backup_id, user_id, require_write=True)
    if _backup_type(payload) != "app":
        raise ValueError("This is not an application backup")
    tables = payload.get("tables") or {}
    # The way back when the wrong backup was chosen.
    safety = create_app_backup(f"Before restoring backup {backup_id}", user_id, automatic=True)
    restored = {}
    previous_profile_ids: set[int] = set()
    if "rtorrent_profiles" in tables:
        with connect() as conn:
            previous_profile_ids = {int(row["id"]) for row in conn.execute("SELECT id FROM rtorrent_profiles").fetchall()}
    with connect() as conn:
        # FK checks are disabled only while rows are restored in backup order.
        # The complete candidate database is validated before this transaction commits.
        conn.execute("PRAGMA foreign_keys = OFF")
        for table in APP_BACKUP_TABLES:
            # Missing tables are tolerated for backwards-compatible older backups;
            # an explicitly present empty table means "restore it as empty".
            if table not in tables:
                continue
            rows = [_rewrite_app_row_compat(table, dict(row)) for row in _dedupe_app_shared_rows(table, tables.get(table) or [])]
            conn.execute(f"DELETE FROM {table}")
            if not rows:
                restored[table] = 0
                continue
            available = _table_columns(conn, table)
            columns = [col for col in rows[0].keys() if col in available]
            if not columns:
                restored[table] = 0
                continue
            placeholders = ",".join("?" for _ in columns)
            for row in rows:
                conn.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES({placeholders})", [row.get(col) for col in columns])
            restored[table] = len(rows)
        _prune_non_backup_fk_orphans(conn, set(APP_BACKUP_TABLES))
        _assert_foreign_keys_valid(conn)
    if "poller_settings" in restored:
        # Note: App restore writes the poller table directly, so drop process-local settings snapshots after the transaction commits.
        from . import poller_control
        poller_control.invalidate_settings_cache()
    if "rtorrent_profiles" in restored:
        # Note: App restore can replace SCGI targets while keeping profile ids, so no runtime snapshot from the pre-restore endpoints may survive.
        from . import preferences
        from .websocket import invalidate_poller_profiles_cache
        with connect() as conn:
            current_profile_ids = [int(row["id"]) for row in conn.execute("SELECT id FROM rtorrent_profiles").fetchall()]
        for profile_id in sorted(previous_profile_ids | set(current_profile_ids)):
            preferences.clear_profile_connection_runtime(profile_id)
        invalidate_poller_profiles_cache()
    return {"restored": restored, "backup_type": "app", "safety_backup_id": safety["id"]}


def _single_profile_row(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    return [sorted(rows, key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)[0]]


def _dedupe_profile_named_rows(rows: list[dict]) -> list[dict]:
    """Collapse legacy per-user definitions into one shared definition per case-insensitive name."""
    chosen: dict[str, dict] = {}
    ordered = sorted(
        (dict(row) for row in rows),
        key=lambda row: (str(row.get("updated_at") or row.get("created_at") or ""), int(row.get("id") or 0)),
        reverse=True,
    )
    for row in ordered:
        key = str(row.get("name") or "").strip().casefold()
        if key and key not in chosen:
            chosen[key] = row
    return list(chosen.values())


def _rewrite_profile_row(table: str, row: dict, user_id: int, target_profile_id: int, target_profile: dict | None = None) -> dict:
    """Rewrite portable profile rows without transferring profile identity/ownership."""
    # Note: Restoring settings never changes who owns the destination profile or its default-profile identity.
    clean = dict(row)
    if table == "rtorrent_profiles":
        clean["id"] = target_profile_id
        if target_profile:
            clean["user_id"] = target_profile.get("user_id")
            clean["is_default"] = int(target_profile.get("is_default") or 0)
            clean["created_at"] = target_profile.get("created_at") or clean.get("created_at")
        return clean
    if "profile_id" in clean:
        clean["profile_id"] = target_profile_id
    if table == "profile_preferences":
        # Personal view state from the backup becomes personal state of the restoring user.
        clean["user_id"] = user_id
    else:
        # Legacy shared-profile backups may contain a misleading `user_id`; it must not become ownership.
        clean.pop("user_id", None)
    if table in {"disk_monitor_preferences", "download_plan_settings", "operation_log_settings"}:
        clean["updated_by_user_id"] = user_id
    elif table in {"labels", "ratio_groups", "automation_rules"}:
        clean["created_by_user_id"] = user_id
        clean["updated_by_user_id"] = user_id
    if table == "poller_settings":
        clean["profile_id"] = target_profile_id
    if "id" in clean and table != "rtorrent_profiles":
        clean.pop("id", None)
    return clean


def _without_admin_settings(tables: dict, target: dict, user_id: int, source_profile_id: int) -> dict:
    """Keep what only an administrator may change as it is now and refuse paths the user must not use."""
    from . import user_paths
    tables, profile_id = dict(tables), int(target["id"])
    if "rss_feeds" in tables and not auth.can_write_profile(source_profile_id, user_id):
        raise PermissionError("Write access to the profile of this backup is required, because feed addresses can contain personal keys")
    user_paths.require_allowed(target, [row.get("move_path") for row in tables.get("ratio_groups") or [] if row.get("enabled") and row.get("action") == "move"], user_id)
    user_paths.require_allowed(target, [row.get("save_path") for row in tables.get("rss_rules") or [] if row.get("enabled")], user_id)
    with connect() as conn:
        disks = _table_rows(conn, "disk_monitor_preferences", "profile_id=?", (profile_id,))
        overrides = _table_rows(conn, "rtorrent_config_overrides", "profile_id=?", (profile_id,))
    if "disk_monitor_preferences" in tables:
        roots = disks[0].get("storage_roots_json") if disks else "[]"
        tables["disk_monitor_preferences"] = [{**row, "storage_roots_json": roots} for row in tables["disk_monitor_preferences"] or []] or disks
    if "rtorrent_config_overrides" in tables:
        tables["rtorrent_config_overrides"] = [row for row in tables["rtorrent_config_overrides"] or [] if row.get("key") not in user_paths.ADMIN_CONFIG_KEYS] + [row for row in overrides if row.get("key") in user_paths.ADMIN_CONFIG_KEYS]
    return tables


def restore_profile_backup(backup_id: int, target_profile_id: int, user_id: int | None = None) -> dict:
    """Restore portable profile settings using source-read/target-write authorization."""
    # Note: Non-admin restores cannot replace rTorrent connection/worker profile fields, and automation rules pass current target authorization before insert.
    user_id = user_id or auth.current_user_id() or default_user_id()
    if not auth.can_write_profile(target_profile_id, user_id):
        raise PermissionError("No write access to profile")
    payload = payload_for_backup(backup_id, user_id, require_write=False)
    if _backup_type(payload) != "profile":
        raise ValueError("This is not a profile backup")
    tables = payload.get("tables") or {}
    from . import automation_rules
    normalized_automations = automation_rules.normalize_rules_for_restore(int(target_profile_id), [dict(row) for row in (tables.get("automation_rules") or [])], int(user_id))
    with connect() as conn:
        target_profile = conn.execute("SELECT * FROM rtorrent_profiles WHERE id=?", (int(target_profile_id),)).fetchone()
        actor = conn.execute("SELECT role,is_active FROM users WHERE id=?", (int(user_id),)).fetchone()
    if not target_profile:
        raise ValueError("Target profile does not exist")
    actor_is_admin = (not auth.enabled()) or bool(actor and actor.get("role") == "admin" and int(actor.get("is_active") or 0))
    restored: dict[str, int] = {}
    if not actor_is_admin:
        tables = _without_admin_settings(tables, dict(target_profile), int(user_id), int(payload.get("source_profile_id") or 0))
    with connect() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        for table in PROFILE_BACKUP_TABLES:
            # An older backup does not know every table; what it does not know stays as it is.
            if table not in tables or (table == "rtorrent_profiles" and not tables[table]):
                continue
            if table == "rtorrent_profiles" and not actor_is_admin:
                restored[table] = 0
                continue
            if table == "automation_rules":
                where = PROFILE_TABLE_FILTERS.get(table)
                conn.execute(f"DELETE FROM {table} WHERE {where}", _profile_filter_params(table, user_id, int(target_profile_id)))
                now = utcnow()
                for rule in normalized_automations:
                    conn.execute(
                        "INSERT INTO automation_rules(created_by_user_id,updated_by_user_id,profile_id,name,enabled,conditions_json,effects_json,cooldown_minutes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (int(user_id), int(user_id), int(target_profile_id), str(rule.get("name") or "Automation rule"), 1 if rule.get("enabled", True) else 0, json.dumps(rule.get("conditions") or []), json.dumps(rule.get("effects") or []), max(0, int(rule.get("cooldown_minutes") or 0)), now, now),
                    )
                restored[table] = len(normalized_automations)
                continue
            rows = tables.get(table) or []
            if table in {"disk_monitor_preferences", "download_plan_settings", "operation_log_settings"}:
                rows = _single_profile_row([dict(row) for row in rows])
            elif table in {"labels", "ratio_groups"}:
                rows = _dedupe_profile_named_rows([dict(row) for row in rows])
            where = PROFILE_TABLE_FILTERS.get(table)
            params = _profile_filter_params(table, user_id, int(target_profile_id))
            conn.execute(f"DELETE FROM {table} WHERE {where}", params)
            if not rows:
                restored[table] = 0
                continue
            count = 0
            for row in rows:
                clean = _rewrite_profile_row(table, dict(row), user_id, int(target_profile_id), dict(target_profile))
                available = _table_columns(conn, table)
                columns = [col for col in clean.keys() if col in available]
                if not columns:
                    continue
                placeholders = ",".join("?" for _ in columns)
                conn.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES({placeholders})", [clean.get(col) for col in columns])
                count += 1
            restored[table] = count
        _assert_foreign_keys_valid(conn)
    if "poller_settings" in restored:
        from . import poller_control
        poller_control.invalidate_settings_cache(int(target_profile_id))
    if actor_is_admin and restored.get("rtorrent_profiles"):
        from . import preferences
        from .websocket import invalidate_poller_profiles_cache
        preferences.clear_profile_connection_runtime(int(target_profile_id))
        invalidate_poller_profiles_cache()
    return {"restored": restored, "backup_type": "profile", "profile_id": int(target_profile_id)}


def restore_backup(backup_id: int, user_id: int | None = None, profile_id: int | None = None) -> dict:
    # Note: Backup contents are a readable source; only the selected destination requires write permission.
    payload = payload_for_backup(backup_id, user_id, require_write=False)
    if _backup_type(payload) == "profile":
        target = profile_id or payload.get("source_profile_id")
        if not target:
            raise ValueError("Missing target profile")
        return restore_profile_backup(backup_id, int(target), user_id)
    return restore_app_backup(backup_id, user_id)


def delete_backup(backup_id: int, user_id: int | None = None) -> dict:
    user_id = user_id or auth.current_user_id() or default_user_id()
    with connect() as conn:
        row = conn.execute("SELECT id,user_id,COALESCE(backup_type,'app') AS backup_type,profile_id FROM app_backups WHERE id=?", (backup_id,)).fetchone()
        if not row or not _backup_row_writable(row, user_id):
            raise ValueError("Backup not found")
        cur = conn.execute("DELETE FROM app_backups WHERE id=?", (backup_id,))
    if not cur.rowcount:
        raise ValueError("Backup not found")
    return {"deleted": backup_id}

def _settings_row_key(user_id: int | None = None, backup_type: str = "app", profile_id: int | None = None) -> str:
    uid = user_id or auth.current_user_id() or default_user_id()
    scope = "profile" if backup_type == "profile" else "app"
    if scope == "profile":
        return f"{AUTO_BACKUP_SETTINGS_KEY}:profile:{int(profile_id or 0)}"
    return f"{AUTO_BACKUP_SETTINGS_KEY}:app:{uid}"

def _latest_backup_created_at(user_id: int, backup_type: str = "app", profile_id: int | None = None) -> str | None:
    clauses = ["COALESCE(backup_type,'app')=?"]
    params: list[object] = [backup_type]
    if backup_type == "profile":
        clauses.append("profile_id=?")
        params.append(int(profile_id or 0))
    else:
        clauses.append("user_id=?")
        params.append(user_id)
    with connect() as conn:
        row = conn.execute(
            f"SELECT created_at FROM app_backups WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, id DESC LIMIT 1",
            tuple(params),
        ).fetchone()
    return str(row["created_at"] or "") if row and row.get("created_at") else None

def _preview_value(value: object) -> object:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    return text if len(text) <= BACKUP_PREVIEW_VALUE_LIMIT else f"{text[:BACKUP_PREVIEW_VALUE_LIMIT]}..."


def _preview_row(row: dict) -> dict:
    output = {}
    for key, value in row.items():
        lowered = str(key).lower()
        output[key] = "[hidden]" if any(secret in lowered for secret in BACKUP_PREVIEW_SENSITIVE_KEYS) else _preview_value(value)
    return output


def _legacy_profile_auto_backup_row(conn, profile_id: int, user_id: int):
    """Return the best legacy per-user schedule for a profile when no canonical profile schedule exists."""
    # Note: Legacy schedules were keyed by the viewer; prefer the current profile owner so the system scheduler and UI resolve one stable policy.
    profile_id = int(profile_id or 0)
    owner_id = _profile_owner_for_backup(profile_id)
    rows = conn.execute(
        "SELECT key,value FROM app_settings WHERE key LIKE ?",
        (f"{AUTO_BACKUP_SETTINGS_KEY}:profile:%:{profile_id}",),
    ).fetchall()
    ranked = []
    for row in rows:
        parts = str(row.get("key") or "").split(":")
        try:
            legacy_user_id = int(parts[-2])
        except (TypeError, ValueError, IndexError):
            continue
        rank = 0 if legacy_user_id == owner_id else 1 if legacy_user_id == int(user_id or 0) else 2
        ranked.append((rank, legacy_user_id, row))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return ranked[0][2] if ranked else None


def get_auto_backup_settings(user_id: int | None = None, backup_type: str = "app", profile_id: int | None = None) -> dict:
    """Return automatic backup settings with profile schedules owned by the profile rather than the viewer."""
    # Note: A canonical profile key is authoritative; legacy viewer-scoped keys are read only as a compatibility fallback.
    user_id = user_id or auth.current_user_id() or default_user_id()
    key = _settings_row_key(user_id, backup_type, profile_id)
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        if not row and backup_type == "profile":
            row = _legacy_profile_auto_backup_row(conn, int(profile_id or 0), int(user_id))
    settings = {**DEFAULT_AUTO_BACKUP_SETTINGS, **_loads(row.get("value") if row else "{}")}
    settings["enabled"] = bool(settings.get("enabled"))
    settings["interval_hours"] = max(1, int(settings.get("interval_hours") or 24))
    settings["retention_days"] = max(1, int(settings.get("retention_days") or 30))
    settings["backup_type"] = "profile" if backup_type == "profile" else "app"
    if backup_type == "profile":
        settings["profile_id"] = int(profile_id or 0)
        settings["owner_user_id"] = _profile_owner_for_backup(int(profile_id or 0))
    else:
        settings["owner_user_id"] = user_id or auth.current_user_id() or default_user_id()
    with connect() as conn:
        settings["owner_name"] = _user_label(conn, settings["owner_user_id"])
    return settings


def save_auto_backup_settings(data: dict, user_id: int | None = None, backup_type: str = "app", profile_id: int | None = None) -> dict:
    user_id = user_id or auth.current_user_id() or default_user_id()
    backup_type = "profile" if backup_type == "profile" else "app"
    if backup_type == "app":
        _require_admin(user_id)
    else:
        # Note: Profile backup schedules affect profile operations, so read-only users may view/export backups but cannot change automation.
        if not profile_id or not auth.can_write_profile(int(profile_id), user_id):
            raise PermissionError("No write access to profile")
    current = get_auto_backup_settings(user_id, backup_type, profile_id)
    settings = {
        **current,
        "enabled": bool(data.get("enabled")),
        "interval_hours": max(1, int(data.get("interval_hours") or current["interval_hours"])),
        "retention_days": max(1, int(data.get("retention_days") or current["retention_days"])),
        "last_run_at": current.get("last_run_at"),
    }
    key = _settings_row_key(user_id, backup_type, profile_id)
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (key, json.dumps(settings)))
    return settings



def _backup_owner_info(backup_id: int) -> dict:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT b.user_id,COALESCE(u.display_name,u.username,u.email,'user ' || b.user_id) AS owner_name
            FROM app_backups b
            LEFT JOIN users u ON u.id=b.user_id
            WHERE b.id=?
            """,
            (int(backup_id),),
        ).fetchone()
    return {"owner_user_id": row.get("user_id") if row else None, "owner_name": row.get("owner_name") if row else ""}

def preview_backup(backup_id: int, user_id: int | None = None) -> dict:
    payload = payload_for_backup(backup_id, user_id)
    tables = payload.get("tables") or {}
    owner = _backup_owner_info(backup_id)
    return {
        "version": payload.get("version"),
        "owner_user_id": owner.get("owner_user_id"),
        "owner_name": owner.get("owner_name"),
        "created_at": payload.get("created_at"),
        "backup_type": _backup_type(payload),
        "source_profile_id": payload.get("source_profile_id"),
        "automatic": bool(payload.get("automatic")),
        "tables": [
            {
                "name": table,
                "rows": len(rows or []),
                "columns": list((rows[0] or {}).keys()) if rows else [],
                "sample": [_preview_row(dict(row)) for row in (rows or [])[:BACKUP_PREVIEW_ROW_LIMIT]],
            }
            for table, rows in tables.items()
        ],
    }


def prune_old_backups(user_id: int | None = None, retention_days: int = 30, backup_type: str = "app", profile_id: int | None = None) -> int:
    user_id = user_id or auth.current_user_id() or default_user_id()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))).isoformat(timespec="seconds")
    # Backups made by hand are kept until somebody deletes them.
    clauses = ["COALESCE(backup_type,'app')=?", "created_at<?", "json_extract(payload_json,'$.automatic')=1"]
    params: list[object] = [backup_type, cutoff]
    if backup_type == "profile":
        clauses.append("profile_id=?")
        params.append(int(profile_id or 0))
    else:
        clauses.append("user_id=?")
        params.append(user_id)
    with connect() as conn:
        cur = conn.execute(f"DELETE FROM app_backups WHERE {' AND '.join(clauses)}", tuple(params))
    return int(cur.rowcount or 0)

def _should_run(settings: dict, last_value: str | None) -> bool:
    now = datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(str(last_value).replace("Z", "+00:00")) if last_value else None
    except Exception:
        last = None
    return not last or now - last >= timedelta(hours=settings["interval_hours"])


def _save_auto_backup_runtime(settings: dict, user_id: int, backup_type: str, profile_id: int | None) -> None:
    # Note: Scheduler runtime timestamps update the existing schedule without impersonating a user or re-authorizing a configured system task.
    key = _settings_row_key(user_id, backup_type, profile_id)
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (key, json.dumps(settings)))


def maybe_create_automatic_backup(user_id: int | None = None, backup_type: str = "app", profile_id: int | None = None) -> dict | None:
    user_id = user_id or default_user_id()
    backup_type = "profile" if backup_type == "profile" else "app"
    if backup_type == "app" and not _is_admin_user(user_id):
        return None
    if backup_type == "profile" and not profile_id:
        return None
    if backup_type == "profile":
        # Note: Automatic profile backups run as the system using the current profile owner only as backup ownership metadata.
        user_id = _profile_owner_for_backup(int(profile_id))
    settings = get_auto_backup_settings(user_id, backup_type, profile_id)
    if not settings.get("enabled"):
        return None
    last_value = settings.get("last_run_at") or _latest_backup_created_at(user_id, backup_type, profile_id)
    if not _should_run(settings, last_value):
        if settings.get("last_run_at") != last_value:
            settings["last_run_at"] = last_value
            _save_auto_backup_runtime(settings, user_id, backup_type, profile_id)
        return None
    now = datetime.now(timezone.utc)
    if backup_type == "profile":
        backup = create_profile_backup(f"Automatic profile backup {now.isoformat(timespec='seconds')}", int(profile_id or 0), user_id, automatic=True, system_execution=True)
    else:
        backup = create_app_backup(f"Automatic application backup {now.isoformat(timespec='seconds')}", user_id, automatic=True)
    settings["last_run_at"] = backup.get("created_at") or now.isoformat(timespec="seconds")
    _save_auto_backup_runtime(settings, user_id, backup_type, profile_id)
    prune_old_backups(user_id, settings["retention_days"], backup_type, profile_id)
    return backup


def _profile_schedule_keys() -> list[tuple[int, int]]:
    prefix = f"{AUTO_BACKUP_SETTINGS_KEY}:profile:"
    keys: set[tuple[int, int]] = set()
    with connect() as conn:
        rows = conn.execute("SELECT key FROM app_settings WHERE key LIKE ?", (prefix + "%",)).fetchall()
    for row in rows:
        parts = str(row.get("key") or "").split(":")
        try:
            if len(parts) >= 5:
                # Legacy key: backup:auto:profile:{uid}:{profile_id}
                keys.add((int(parts[-2]), int(parts[-1])))
            elif len(parts) >= 4:
                profile_id = int(parts[-1])
                keys.add((_profile_owner_for_backup(profile_id), profile_id))
        except Exception:
            continue
    return sorted(keys)


def _profile_owner_for_backup(profile_id: int) -> int:
    with connect() as conn:
        row = conn.execute("SELECT user_id FROM rtorrent_profiles WHERE id=?", (int(profile_id),)).fetchone()
        if row and row.get("user_id"):
            return int(row["user_id"])
        row = conn.execute("SELECT user_id FROM user_profile_permissions WHERE profile_id=? AND access_level='full' ORDER BY user_id LIMIT 1", (int(profile_id),)).fetchone()
        if row and row.get("user_id"):
            return int(row["user_id"])
    return default_user_id()

def start_scheduler() -> None:
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        _scheduler_started = True

    def loop() -> None:
        while True:
            try:
                with connect() as conn:
                    rows = conn.execute("SELECT id FROM users WHERE is_active=1 AND role='admin'").fetchall()
                user_ids = [int(row["id"]) for row in rows] or [default_user_id()]
                for uid, backup_type, pid in [(uid, "app", None) for uid in user_ids] + [(uid, "profile", pid) for uid, pid in _profile_schedule_keys()]:
                    try:
                        maybe_create_automatic_backup(uid, backup_type, pid)
                    except Exception:
                        LOGGER.exception("Automatic %s backup failed (user %s, profile %s)", backup_type, uid, pid)
            except Exception:
                LOGGER.exception("Backup scheduler failed")
            time.sleep(300)

    threading.Thread(target=loop, daemon=True, name="pytorrent-backup-scheduler").start()
