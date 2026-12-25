from __future__ import annotations
import logging
import threading

from ._shared import *
from ..services.rtorrent.diagnostics import profile_diagnostics, passive_profile_diagnostics
from ..services import auth, user_paths
from ..services.deletion import DeletionError
from ..utils import human_size

LOGGER = logging.getLogger(__name__)

@bp.get("/profiles")
def profiles_list():
    profiles = []
    diagnostics = []
    for row in preferences.list_profiles():
        item = dict(auth.public_profile(row))
        # Note: Frontend actions can hide write-only operations without trusting this flag; backend still enforces permissions.
        item["can_read"] = auth.can_access_profile(int(item.get("id") or 0), auth.current_user_id() or default_user_id())
        item["can_write"] = auth.can_write_profile(int(item.get("id") or 0), auth.current_user_id() or default_user_id())
        item["capabilities"] = auth.capabilities(int(item.get("id") or 0), auth.current_user_id() or default_user_id())
        stats = preferences.get_profile_runtime_stats(int(item.get("id") or 0))
        if stats:
            stats["total_size_h"] = human_size(stats.get("total_size_bytes"))
            stats["completed_h"] = human_size(stats.get("completed_bytes"))
            stats["downloaded_h"] = human_size(stats.get("downloaded_bytes"))
            stats["uploaded_h"] = human_size(stats.get("uploaded_bytes"))
            item["runtime_stats"] = stats
        settings = backup_service.get_auto_backup_settings(default_user_id(), "profile", int(item.get("id") or 0))
        item["profile_backup_enabled"] = bool(settings.get("enabled"))
        item["profile_backup_interval_hours"] = settings.get("interval_hours")
        item["profile_backup_retention_days"] = settings.get("retention_days")
        profiles.append(item)
        # Note: Profile picker health/version data comes from the existing poller snapshot, avoiding a second HTTP render pass and any live SCGI work.
        diagnostics.append(passive_profile_diagnostics(item))
    active_row = preferences.active_profile()
    active_id = int((active_row or {}).get("id") or 0)
    # Note: Return the same backend-enriched capability object for the active profile so admin-only UX never depends on a raw profile row.
    active_item = next((item for item in profiles if int(item.get("id") or 0) == active_id), None) if active_id else None
    return ok({
        "profiles": profiles,
        "diagnostics": diagnostics,
        "active": active_item,
        "can_manage_profiles": (not auth.enabled()) or auth.is_admin(),
        "capabilities": auth.capabilities(active_id or None),
    })



@bp.post("/profiles")
def profiles_create():
    try:
        return ok({"profile": preferences.save_profile(request.json or {})})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.put("/profiles/<int:profile_id>")
def profiles_update(profile_id: int):
    try:
        return ok({"profile": preferences.update_profile(profile_id, request.json or {})})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400



@bp.delete("/profiles/<int:profile_id>")
def profiles_delete(profile_id: int):
    try:
        deleted = preferences.delete_profile(profile_id)
        return ok({"deleted": deleted, "profiles": [auth.public_profile(row) for row in preferences.list_profiles()], "active": auth.public_profile(preferences.active_profile())})
    except DeletionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404



def _save_runtime_stats(profile: dict, user_id: int) -> None:
    profile_id = int(profile["id"])
    try:
        if torrent_cache.age_seconds(profile_id) is not None:
            preferences.save_profile_runtime_stats(profile, torrent_cache.snapshot(profile_id), user_id=user_id)
    except Exception:
        LOGGER.warning("Totals of profile %s were not saved", profile_id, exc_info=True)


@bp.post("/profiles/<int:profile_id>/activate")
def profiles_activate(profile_id: int):
    try:
        profile = preferences.activate_profile(profile_id)
        # Note: Profile activation is intentionally DB/cache-only. A broken SCGI endpoint must never block recovery profile selection.
        user_id = auth.current_user_id() or default_user_id()
        # The browser waits for this answer before it asks for the list, so the totals of all torrents are counted aside.
        threading.Thread(target=_save_runtime_stats, args=(profile, user_id), name=f"profile-stats-{profile_id}", daemon=True).start()
        # Note: Return the last application-owned status snapshot immediately; the poller refreshes it asynchronously after selection.
        cached_status = profile_status_cache.get_status(profile_id)
        cached_port_check = cached_port_check_status(profile=profile, user_id=default_user_id())
        poller_control.request_immediate_poll(profile_id)
        return ok({
            "profile": auth.public_profile(profile),
            "can_write": auth.can_write_profile(int(profile.get("id") or 0), auth.current_user_id() or default_user_id()),
            "capabilities": auth.capabilities(int(profile.get("id") or 0), auth.current_user_id() or default_user_id()),
            "status_cache": cached_status,
            "status_cache_ready": cached_status is not None,
            "port_check_cache": cached_port_check,
            "port_check_cache_ready": bool(cached_port_check.get("cache_ready")),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404



@bp.post("/profiles/test")
def profiles_test_unsaved():
    data = request.get_json(silent=True) or {}
    profile = {
        "id": data.get("id"),
        "name": data.get("name") or "test",
        "scgi_url": data.get("scgi_url") or "",
        "timeout_seconds": data.get("timeout_seconds") or 5,
    }
    return ok({"diagnostics": profile_diagnostics(profile)})


@bp.get("/profiles/<int:profile_id>/diagnostics")
def profiles_diagnostics(profile_id: int):
    profile = preferences.get_profile(profile_id)
    if not profile:
        return jsonify({"ok": False, "error": "Profile not found"}), 404
    return ok({"diagnostics": profile_diagnostics(profile)})


@bp.get("/profiles/diagnostics")
def profiles_diagnostics_all():
    rows = preferences.list_profiles()
    # Note: Automatic profile-list refreshes are passive; explicit per-profile diagnostics still run the complete live SCGI checks.
    diagnostics = [passive_profile_diagnostics(profile) for profile in rows]
    return ok({"diagnostics": diagnostics})


@bp.get("/profiles/export")
def profiles_export():
    require_admin()
    return ok(preferences.export_profiles())


@bp.post("/profiles/import")
def profiles_import():
    try:
        rows = preferences.import_profiles(request.get_json(silent=True) or {})
        return ok({"profiles": rows})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@bp.get("/preferences")
def prefs_get():
    profile_id = request_profile_id()
    # Note: Echo the resolved profile so the browser can discard a preference response that completed after a profile switch.
    return ok({"preferences": preferences.get_preferences(profile_id=profile_id), "profile_id": profile_id})



@bp.post("/preferences")
def prefs_save():
    payload = request.get_json(silent=True) or {}
    # Personal/global preferences never modify shared rTorrent state. Only shared profile fields require write access.
    require_write = preferences.has_shared_profile_preference_fields(payload)
    profile_id = request_profile_id(require_write=require_write)
    # Note: Echo the resolved profile so delayed saves can be ignored after a profile switch.
    return ok({"preferences": preferences.save_preferences(payload, profile_id=profile_id), "profile_id": profile_id})


@bp.post("/preferences/table-columns/recommended")
def prefs_table_columns_recommended():
    # Note: Applies the backend-owned recommended desktop and mobile column layout.
    # Recommended columns are personal per-profile UI state, so read access to the profile is enough.
    return ok({"preferences": preferences.apply_recommended_table_columns(profile_id=request_profile_id(require_write=False))})


@bp.post("/profile-copy")
def profile_copy_scope():
    # Personal copies write only the signed-in user's (user, profile) row; shared copies require write access to the target profile.
    from ..services import profile_copy

    payload = request.get_json(silent=True) or {}
    try:
        source_profile_id = int(payload.get("source_profile_id") or 0)
        scope = str(payload.get("scope") or "").strip()
        scope_kind = profile_copy.copy_scope_kind(scope)
        target_profile_id = request_profile_id(require_write=scope_kind == profile_copy.PROFILE_SHARED_SCOPE)
        user_id = auth.current_user_id() or default_user_id()
        if not target_profile_id:
            raise ValueError("No target profile")
        result = profile_copy.copy_profile_scope(source_profile_id, int(target_profile_id), scope, user_id=user_id)
        return ok({"copy": result})
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500



@bp.get("/labels")
def labels_list():
    profile = request_profile()
    pid = profile["id"] if profile else None
    if not pid:
        return ok({"labels": []})
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT l.*,
                   COALESCE(cu.display_name,cu.username,cu.email,'user ' || l.created_by_user_id) AS created_by_name,
                   COALESCE(uu.display_name,uu.username,uu.email,'user ' || l.updated_by_user_id) AS updated_by_name,
                   COALESCE(cu.display_name,cu.username,cu.email,'user ' || l.created_by_user_id) AS owner_name
            FROM labels l
            LEFT JOIN users cu ON cu.id=l.created_by_user_id
            LEFT JOIN users uu ON uu.id=l.updated_by_user_id
            WHERE l.profile_id=?
            ORDER BY l.name COLLATE NOCASE, l.id
            """,
            (pid,),
        ).fetchall()
    return ok({"labels": rows})



@bp.post("/labels")
def labels_save():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Missing label name"}), 400
    if not auth.can_write_profile(int(profile["id"]), default_user_id()):
        return jsonify({"ok": False, "error": "No write access to profile"}), 403
    now = utcnow()
    actor_id = default_user_id()
    with connect() as conn:
        existing = conn.execute("SELECT id FROM labels WHERE profile_id=? AND lower(name)=lower(?) ORDER BY id LIMIT 1", (profile["id"], name)).fetchone()
        if existing:
            conn.execute("UPDATE labels SET color=?, updated_by_user_id=?, updated_at=? WHERE id=?", (data.get("color") or "#64748b", actor_id, now, existing["id"]))
        else:
            conn.execute("INSERT INTO labels(created_by_user_id,updated_by_user_id,profile_id,name,color,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (actor_id, actor_id, profile["id"], name, data.get("color") or "#64748b", now, now))
    return labels_list()



@bp.delete("/labels/<int:label_id>")
def labels_delete(label_id: int):
    profile = request_profile()
    pid = profile["id"] if profile else None
    if not pid or not auth.can_write_profile(int(pid), default_user_id()):
        return jsonify({"ok": False, "error": "No write access to profile"}), 403
    with connect() as conn:
        conn.execute("DELETE FROM labels WHERE id=? AND profile_id=?", (label_id, pid))
    return labels_list()



@bp.get("/ratio-groups")
def ratio_groups_list():
    profile = request_profile()
    pid = profile["id"] if profile else None
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT g.*,
                   COALESCE(cu.display_name,cu.username,cu.email,'user ' || g.created_by_user_id) AS created_by_name,
                   COALESCE(uu.display_name,uu.username,uu.email,'user ' || g.updated_by_user_id) AS updated_by_name,
                   COALESCE(cu.display_name,cu.username,cu.email,'user ' || g.created_by_user_id) AS owner_name
            FROM ratio_groups g
            LEFT JOIN users cu ON cu.id=g.created_by_user_id
            LEFT JOIN users uu ON uu.id=g.updated_by_user_id
            WHERE g.profile_id=?
            ORDER BY g.name COLLATE NOCASE, g.id
            """,
            (pid or 0,),
        ).fetchall() if pid else []
        history = conn.execute("SELECT * FROM ratio_history WHERE profile_id=? ORDER BY id DESC LIMIT 50", (pid or 0,)).fetchall() if pid else []
    return ok({"groups": rows, "history": history})



@bp.post("/ratio-groups")
def ratio_groups_save():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Missing group name"}), 400
    if not auth.can_write_profile(int(profile["id"]), default_user_id()):
        return jsonify({"ok": False, "error": "No write access to profile"}), 403
    action = str(data.get("action") or "stop")
    if action not in {"stop", "pause", "remove", "remove_data", "move", "set_label"}:
        return jsonify({"ok": False, "error": f"Unknown action: {action}"}), 400
    if action == "move" and not str(data.get("move_path") or "").strip().startswith("/"):
        return jsonify({"ok": False, "error": "Enter the full path for the move action"}), 400

    if action == "move" and data.get("enabled", True):
        user_paths.require_allowed(profile, [data.get("move_path")], default_user_id())

    def number(key, default, kind=int):
        # Zero is a real value here: it turns the condition off.
        value = data.get(key)
        return kind(default if value in (None, "") else value)

    if not any((number("min_ratio", 1, float), number("max_ratio", 2, float), number("seed_time_minutes", 0), number("min_seed_time_minutes", 0))):
        return jsonify({"ok": False, "error": "Set a ratio or a seed time, otherwise the rule applies to every completed torrent"}), 400
    now = utcnow()
    actor_id = default_user_id()
    with connect() as conn:
        existing = conn.execute("SELECT id FROM ratio_groups WHERE profile_id=? AND lower(name)=lower(?) ORDER BY id LIMIT 1", (profile["id"], name)).fetchone()
        values = (number("min_ratio", 1, float), number("max_ratio", 2, float), number("seed_time_minutes", 0), number("min_seed_time_minutes", 0), 1 if data.get("ignore_private", True) else 0, 1 if data.get("ignore_active_upload", True) else 0, number("active_upload_min_bytes", 1024), data.get("move_path") or "", data.get("set_label") or "", action, 1 if data.get("enabled", True) else 0, now)
        if existing:
            conn.execute(
                """UPDATE ratio_groups SET min_ratio=?,max_ratio=?,seed_time_minutes=?,min_seed_time_minutes=?,ignore_private=?,ignore_active_upload=?,active_upload_min_bytes=?,move_path=?,set_label=?,action=?,enabled=?,updated_at=?,updated_by_user_id=? WHERE id=? AND profile_id=?""",
                (*values, actor_id, existing["id"], profile["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO ratio_groups(created_by_user_id,updated_by_user_id,profile_id,name,min_ratio,max_ratio,seed_time_minutes,min_seed_time_minutes,ignore_private,ignore_active_upload,active_upload_min_bytes,move_path,set_label,action,enabled,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (actor_id, actor_id, profile["id"], name, *values[:-1], now, now),
            )
    return ratio_groups_list()



@bp.delete("/ratio-groups/<int:group_id>")
def ratio_groups_delete(group_id: int):
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    if not auth.can_write_profile(int(profile["id"]), default_user_id()):
        return jsonify({"ok": False, "error": "No write access to profile"}), 403
    with connect() as conn:
        # Note: Assignments are runtime links; history stays as an audit trail without a dangling group id.
        conn.execute("DELETE FROM ratio_assignments WHERE group_id=? AND profile_id=?", (int(group_id), int(profile["id"])))
        conn.execute("UPDATE ratio_history SET group_id=NULL WHERE group_id=? AND profile_id=?", (int(group_id), int(profile["id"])))
        deleted = conn.execute("DELETE FROM ratio_groups WHERE id=? AND profile_id=?", (int(group_id), int(profile["id"]))).rowcount
    if not deleted:
        return jsonify({"ok": False, "error": "Ratio group not found"}), 404
    return ratio_groups_list()


@bp.post("/ratio-groups/check")
def ratio_groups_check():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    return ok({"result": ratio_rules.check(profile, default_user_id())})


