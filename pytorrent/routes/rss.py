from __future__ import annotations
import re
from urllib.parse import urlsplit
from ._shared import *
from ..services import auth, user_paths

def _active_profile_or_400():
    profile = request_profile()
    if not profile:
        return None
    return profile


def _number(data: dict, key: str, default: int = 0, minimum: int = 0) -> int:
    value = data.get(key)
    try:
        return max(minimum, int(default if value in (None, "") else value))
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a whole number") from None


def _feed_values(data: dict) -> tuple:
    url = str(data.get("url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("The feed address must start with http:// or https://")
    return str(data.get("name") or "RSS"), url, 1 if data.get("enabled", True) else 0, _number(data, "interval_minutes", 30, 5)


def _check_patterns(data: dict) -> None:
    for key in ("pattern", "exclude_pattern"):
        try:
            re.compile(str(data.get(key) or ""))
        except re.error as exc:
            raise ValueError(f"{key} is not a valid regular expression: {exc}") from None


@bp.get("/rss")
def rss_list():
    profile = _active_profile_or_400()
    if not profile:
        return ok({"feeds": [], "rules": [], "history": []})
    pid = int(profile["id"])
    with connect() as conn:
        feeds = conn.execute("SELECT * FROM rss_feeds WHERE profile_id=? ORDER BY name", (pid,)).fetchall()
        rules = conn.execute("SELECT * FROM rss_rules WHERE profile_id=? ORDER BY name", (pid,)).fetchall()
        history = conn.execute("SELECT * FROM rss_history WHERE profile_id=? ORDER BY id DESC LIMIT 80", (pid,)).fetchall()
    if not auth.can_write_profile(pid, auth.current_user_id()):
        # The addresses usually contain the personal key of the tracker account.
        feeds = [{**feed, "url": urlsplit(str(feed["url"] or "")).hostname or ""} for feed in feeds]
        history = [{**item, "link": urlsplit(str(item["link"] or "")).hostname or ""} for item in history]
    return ok({"feeds": feeds, "rules": rules, "history": history})


@bp.post("/rss/feeds")
def rss_feed_save():
    profile = _active_profile_or_400()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    now = utcnow()
    feed_id = data.get("id")
    pid = int(profile["id"])
    try:
        values = _feed_values(data)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    with connect() as conn:
        if feed_id:
            conn.execute(
                "UPDATE rss_feeds SET name=?,url=?,enabled=?,interval_minutes=?,updated_at=? WHERE id=? AND profile_id=?",
                (*values, now, feed_id, pid),
            )
        else:
            conn.execute(
                "INSERT INTO rss_feeds(profile_id,name,url,enabled,interval_minutes,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (pid, *values, now, now),
            )
    return rss_list()


@bp.delete("/rss/feeds/<int:feed_id>")
def rss_feed_delete(feed_id: int):
    profile = _active_profile_or_400()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    with connect() as conn:
        conn.execute("UPDATE rss_history SET feed_id=NULL WHERE feed_id=? AND profile_id=?", (feed_id, int(profile["id"])))
        conn.execute("DELETE FROM rss_feeds WHERE id=? AND profile_id=?", (feed_id, int(profile["id"])))
    return rss_list()


@bp.post("/rss/rules")
def rss_rule_save():
    profile = _active_profile_or_400()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    data = request.get_json(silent=True) or {}
    now = utcnow()
    rule_id = data.get("id")
    pid = int(profile["id"])
    try:
        _check_patterns(data)
        min_size, max_size = _number(data, "min_size_mb"), _number(data, "max_size_mb")
        season, episode = _number(data, "season") or None, _number(data, "episode") or None
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if data.get("enabled", True):
        user_paths.require_allowed(profile, [data.get("save_path")], auth.current_user_id())
    values = (
        data.get("name") or "Rule",
        data.get("pattern") or ".*",
        data.get("exclude_pattern") or "",
        min_size,
        max_size,
        data.get("category") or "",
        data.get("quality") or "",
        season,
        episode,
        data.get("save_path") or active_default_download_path(profile),
        data.get("label") or "",
        1 if data.get("start", True) else 0,
        1 if data.get("enabled", True) else 0,
        now,
    )
    with connect() as conn:
        if rule_id:
            conn.execute(
                "UPDATE rss_rules SET name=?,pattern=?,exclude_pattern=?,min_size_mb=?,max_size_mb=?,category=?,quality=?,season=?,episode=?,save_path=?,label=?,start=?,enabled=?,updated_at=? WHERE id=? AND profile_id=?",
                (*values, rule_id, pid),
            )
        else:
            conn.execute(
                "INSERT INTO rss_rules(profile_id,name,pattern,exclude_pattern,min_size_mb,max_size_mb,category,quality,season,episode,save_path,label,start,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, *values, now),
            )
    return rss_list()


@bp.delete("/rss/rules/<int:rule_id>")
def rss_rule_delete(rule_id: int):
    profile = _active_profile_or_400()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    with connect() as conn:
        conn.execute("UPDATE rss_history SET rule_id=NULL WHERE rule_id=? AND profile_id=?", (rule_id, int(profile["id"])))
        conn.execute("DELETE FROM rss_rules WHERE id=? AND profile_id=?", (rule_id, int(profile["id"])))
    return rss_list()


@bp.post("/rss/rules/test")
def rss_rule_test():
    data = request.get_json(silent=True) or {}
    try:
        result = rss_service.test_rule(str(data.get("feed_url") or ""), data.get("rule") or data)
        return ok({"result": result})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), (403 if isinstance(exc, PermissionError) else 400)


@bp.post("/rss/check")
def rss_check():
    profile = request_profile()
    if not profile:
        return jsonify({"ok": False, "error": "No profile"}), 400
    return ok(rss_service.check(profile, only_due=False))
