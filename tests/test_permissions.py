"""What users with different rights can reach, also through rules, jobs and lasting connections."""
import json

import pytest

from pytorrent import db
from pytorrent.services import deletion, auth, automation_rules, backup, preferences, profile_copy, rtorrent, user_paths, websocket, workers
from test_security import app, local_login, login  # noqa: F401

HASH = "A" * 40
TABLES = ("automation_rules", "rss_history", "rss_feeds", "rss_rules", "ratio_groups", "jobs", "app_backups", "disk_monitor_preferences", "rtorrent_config_overrides", "operation_logs")


@pytest.fixture
def people(app, local_login, monkeypatch):  # noqa: F811
    """Profiles 1-3. writer: 1 full, 3 read-only. mixed: everything full except 2. reader: 1 read-only."""
    now = db.utcnow()
    monkeypatch.setattr(rtorrent, "default_download_path", lambda profile: "/data")
    monkeypatch.setattr(rtorrent, "resolve_accessible_directory", lambda profile, path: path)
    monkeypatch.setattr(rtorrent, "remote_can_write_directory", lambda profile, path: {"ok": True})
    monkeypatch.setattr(workers, "_submit_job", lambda *args: None)
    ids = {}
    rights = {"writer": [(1, "full"), (3, "ro")], "mixed": [(0, "full"), (2, "ro")], "reader": [(1, "ro")], "nobody": []}
    with db.connect() as conn:
        for number in (2, 3):
            conn.execute("INSERT OR REPLACE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(?,1,?,?,?,?)", (number, f"p{number}", f"scgi://127.0.0.1:{number}", now, now))
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        for name, entries in rights.items():
            ids[name] = conn.execute("INSERT INTO users(username,password_hash,role,is_active,created_at,updated_at) VALUES(?,?,'user',1,?,?)", (name, auth.password_hash("pw"), now, now)).lastrowid
            for profile_id, level in entries:
                conn.execute("INSERT INTO user_profile_permissions(user_id,profile_id,access_level,created_at,updated_at) VALUES(?,?,?,?,?)", (ids[name], profile_id, level, now, now))
        ids["admin"] = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
    yield ids
    with db.connect() as conn:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        for name in rights:
            deletion.purge_user(conn, ids[name])
        conn.execute("DELETE FROM user_preferences WHERE user_id=?", (ids["admin"],))
        conn.execute("DELETE FROM profile_preferences WHERE user_id=?", (ids["admin"],))
        for number in (2, 3):
            deletion.purge_profile(conn, number)


@pytest.fixture
def as_user(app, people):  # noqa: F811
    def client(name):
        result = app.test_client()
        assert login(result, "pw" if name != "admin" else "right-password", name).status_code == 200
        return result
    return client


def _routes(app):  # noqa: F811
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith("/api/") and rule.endpoint != "static" and not rule.endpoint.startswith("qbittorrent."):
            path = rule.rule
            for argument in rule.arguments:
                for kind in ("int:", "path:", "string:", ""):
                    path = path.replace(f"<{kind}{argument}>", "1" if kind == "int:" or argument.endswith("_id") else HASH if "hash" in argument else "start")
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                yield method, path


def test_nothing_without_a_login(app, people):  # noqa: F811
    allowed = {"/api/auth/login", "/api/auth/logout", "/api/auth/me"}
    checked = 0
    for method, path in _routes(app):
        if path in allowed or path.startswith("/api/health"):
            continue
        checked += 1
        assert app.test_client().open(path, method=method, json={} if method != "GET" else None).status_code == 401, (method, path)
    assert checked > 150


def test_reader_and_stranger_cannot_change_a_profile(app, as_user):  # noqa: F811
    personal = ("/api/auth/", "/api/speed/profiles", "/api/preferences", "/api/profile-copy", "/api/health")
    # These only measure the connection.
    reading = auth.PROFILE_READONLY_POST_PATHS | {"/api/connection/diagnostics/probe", "/api/port-check"}
    clients = {"reader": as_user("reader"), "nobody": as_user("nobody")}
    checked, open_ones = 0, []
    for method, path in _routes(app):
        if method == "GET" or path.startswith(personal) or path.endswith("/activate") or path in reading or "/files/download.zip" in path or path.endswith("/download-link"):
            continue
        for name, client in clients.items():
            checked += 1
            for answer in (client.open(path, method=method, json={"profile_id": 1}), client.open(path + "?profile_id=1", method=method, json={"profile_id": 3})):
                refused = answer.status_code in {403, 404} or answer.status_code == 400 and any(text in answer.get_data(as_text=True) for text in ("No profile", "ot found", "404 Not Found"))
                if not refused:
                    open_ones.append((name, method, path, answer.status_code, answer.get_data(as_text=True)[:100]))
    assert not open_ones, "\n".join(map(str, open_ones))
    assert checked >= 140


def test_nothing_of_a_foreign_profile_can_be_read(app, people, as_user, monkeypatch):  # noqa: F811
    """Without access an answer is a refusal or does not concern the requested profile."""
    clients, open_ones = {"reader": as_user("reader"), "nobody": as_user("nobody")}, []
    for method, path in _routes(app):
        if method != "GET" or path.startswith("/api/health"):
            continue
        for name, client in clients.items():
            answer = client.get(path.replace("/profiles/1", "/profiles/2"), query_string={"profile_id": 2})
            text = answer.get_data(as_text=True)
            if answer.status_code == 200 and ('"profile_id":2' in text or '"name":"p2"' in text or "127.0.0.1:2" in text):
                open_ones.append((name, path, text[:300]))
    assert not open_ones, "\n".join(map(str, open_ones))


def test_one_exception_beats_the_entry_for_all_profiles(people):
    assert auth.writable_profile_ids(people["mixed"]) == {1, 3}
    assert auth.writable_profile_ids(people["writer"]) == {1}
    assert auth.writable_profile_ids(people["admin"]) is None
    for name in ("mixed", "writer", "reader", "nobody"):
        assert auth.writable_profile_ids(people[name]) == {pid for pid in (1, 2, 3) if auth.can_write_profile(pid, people[name])}


# --- Automation rules ---

def _transfer(rule, effect):
    return automation_rules._automation_profile_transfer_payload(dict(preferences.get_profile_for_system(1)), effect, 1, True, automation_rules._rule_author(rule))


def test_rule_has_the_rights_of_the_last_editor(people):
    effect = {"type": "profile_transfer", "target_mode": "fixed", "target_profile_id": 2}
    assert _transfer({"created_by_user_id": people["admin"], "updated_by_user_id": people["admin"]}, effect)["target_profile_id"] == 2
    # The rule of an administrator does not give its rights to a user who edits it.
    with pytest.raises(PermissionError):
        _transfer({"created_by_user_id": people["admin"], "updated_by_user_id": people["writer"]}, effect)
    with pytest.raises((PermissionError, ValueError)):
        _transfer({"created_by_user_id": people["admin"], "updated_by_user_id": people["writer"]}, {"type": "profile_transfer", "target_mode": "least_torrents"})
    # The author was deleted.
    with pytest.raises(PermissionError):
        _transfer({"created_by_user_id": None, "updated_by_user_id": None}, effect)


def test_rule_stops_when_its_author_loses_the_target(people):
    rule, effect = {"created_by_user_id": people["mixed"], "updated_by_user_id": people["mixed"]}, {"type": "profile_transfer", "target_profile_id": 3}
    assert _transfer(rule, effect)["target_profile_id"] == 3
    with db.connect() as conn:
        conn.execute("UPDATE users SET is_active=0 WHERE id=?", (people["mixed"],))
    with pytest.raises(PermissionError):
        _transfer(rule, effect)


# --- Paths ---

def test_user_stays_inside_the_download_locations(people, as_user):
    profile = dict(preferences.get_profile_for_system(1))
    for path in ("", "/data", "/data/tv", "/data/tv/../films"):
        user_paths.require_allowed(profile, [path], people["writer"])
    for path in ("/", "/etc", "/data2", "/data/../root/.ssh", "~/.ssh", ".ssh"):
        with pytest.raises(PermissionError):
            user_paths.require_allowed(profile, [path], people["writer"])
        user_paths.require_allowed(profile, [path], people["admin"])
    writer, admin = as_user("writer"), as_user("admin")
    rule = {"name": "r", "conditions": [{"type": "completed"}], "effects": [{"type": "move", "path": "/root/.ssh", "move_data": True}]}
    changes = [
        ("/api/torrents/move", {"hashes": [HASH], "path": "/root/.ssh", "move_data": True}),
        ("/api/torrents/add", {"uris": ["magnet:?xt=urn:btih:" + HASH], "directory": "/etc"}),
        ("/api/rss/rules", {"name": "x", "pattern": "x", "save_path": "/etc"}),
        ("/api/ratio-groups", {"name": "x", "action": "move", "move_path": "/etc"}),
        ("/api/automations", rule),
    ]
    for path, data in changes:
        refused = writer.post(path, json={**data, "profile_id": 1})
        assert refused.status_code == 403 and "outside the download locations" in refused.get_json()["error"], (path, refused.get_json())
        assert admin.post(path, json={**data, "profile_id": 1}).status_code == 200, path
    form = writer.post("/api/torrents/add", data={"profile_id": "1", "uris": "magnet:?xt=urn:btih:" + HASH, "directory": "/etc"}, content_type="multipart/form-data")
    assert form.status_code == 403, form.get_json()


def test_only_an_administrator_moves_the_locations(people, as_user, monkeypatch):
    monkeypatch.setattr(rtorrent, "set_config", lambda *args: {"ok": True, "updated": []})
    writer, admin = as_user("writer"), as_user("admin")
    for client, status in ((writer, 403), (admin, 200)):
        assert client.post("/api/rtorrent-config", json={"profile_id": 1, "values": {"directory.default": "/"}}).status_code == status
        assert client.post("/api/preferences", json={"profile_id": 1, "storage_roots_json": ["/etc"]}).status_code == status
    assert writer.post("/api/rtorrent-config", json={"profile_id": 1, "values": {"dht.port": "6881"}}).status_code == 200
    # The location chosen by the administrator works for the user now, and saving the same list again is no change.
    user_paths.require_allowed(dict(preferences.get_profile_for_system(1)), ["/etc/x"], people["writer"])
    assert writer.post("/api/preferences", json={"profile_id": 1, "storage_roots_json": ["/etc"]}).status_code == 200


def test_restore_and_copy_do_not_bring_foreign_settings(people):
    now = db.utcnow()
    with db.connect() as conn:
        conn.execute("INSERT INTO rss_feeds(profile_id,name,url,enabled,interval_minutes,created_at,updated_at) VALUES(3,'f','https://tracker.example/rss?key=secret',1,30,?,?)", (now, now))
        conn.execute("INSERT INTO rtorrent_config_overrides(profile_id,key,value,apply_on_start,updated_at) VALUES(1,'directory.default','/',1,?)", (now,))
        conn.execute("INSERT INTO disk_monitor_preferences(profile_id,updated_by_user_id,storage_roots_json,created_at,updated_at) VALUES(1,1,'[\"/etc\"]',?,?)", (now, now))
    with pytest.raises(PermissionError):
        profile_copy.copy_rss(3, 1, people["writer"])
    foreign = backup.create_profile_backup("b", 3, people["admin"])
    with pytest.raises(PermissionError):
        backup.restore_profile_backup(foreign["id"], 1, people["writer"])
    own = backup.create_profile_backup("b", 1, people["admin"])
    with db.connect() as conn:
        conn.execute("DELETE FROM rtorrent_config_overrides")
        conn.execute("UPDATE disk_monitor_preferences SET storage_roots_json='[]'")
    backup.restore_profile_backup(own["id"], 1, people["writer"])
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM rtorrent_config_overrides").fetchall()
        assert conn.execute("SELECT storage_roots_json FROM disk_monitor_preferences WHERE profile_id=1").fetchone()["storage_roots_json"] == "[]"


# --- Other ---

def test_request_cannot_jump_the_queue(people, as_user):
    data = {"profile_id": 1, "hashes": [HASH], "force_job": True, "priority_job": True, "source": "rss", "job_context": {"source": "rss"}, "__resume_state": {"x": 1}}
    assert as_user("writer").post("/api/torrents/stop", json=data).status_code == 200
    with db.connect() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM jobs ORDER BY created_at DESC LIMIT 1").fetchone()["payload_json"])
    assert not {"force_job", "priority_job", "source", "__resume_state"} & set(payload) and payload["job_context"]["source"] == "api"


def test_feed_keys_are_hidden_from_readers(people, as_user):
    with db.connect() as conn:
        conn.execute("INSERT INTO rss_feeds(profile_id,name,url,enabled,interval_minutes,created_at,updated_at) VALUES(1,'f','https://tracker.example/rss?key=secret',1,30,?,?)", (db.utcnow(), db.utcnow()))
    assert "secret" in as_user("writer").get("/api/rss?profile_id=1").get_data(as_text=True)
    answer = as_user("reader").get("/api/rss?profile_id=1").get_data(as_text=True)
    assert "secret" not in answer and "tracker.example" in answer


def test_open_connection_ends_with_the_rights(people, monkeypatch):
    ended = []

    class Server:
        def disconnect(self, sid, namespace):
            ended.append(sid)

    socketio = type("SocketIO", (), {"server": Server()})()
    with db.connect() as conn:
        stamps = {name: auth._session_stamp(conn.execute("SELECT password_hash FROM users WHERE id=?", (people[name],)).fetchone()["password_hash"]) for name in ("writer", "reader", "mixed")}
    monkeypatch.setattr(websocket, "_socket_profiles", {"w": 1, "r": 1, "m": 1})
    monkeypatch.setattr(websocket, "_socket_logins", {"w": (people["writer"], stamps["writer"]), "r": (people["reader"], stamps["reader"]), "m": (people["mixed"], stamps["mixed"])})
    websocket._disconnect_outdated_logins(socketio)
    assert ended == []
    with db.connect() as conn:
        conn.execute("UPDATE users SET password_hash='changed' WHERE id=?", (people["writer"],))
        conn.execute("DELETE FROM user_profile_permissions WHERE user_id=?", (people["reader"],))
        conn.execute("UPDATE users SET is_active=0 WHERE id=?", (people["mixed"],))
    websocket._disconnect_outdated_logins(socketio)
    assert sorted(ended) == ["m", "r", "w"]
