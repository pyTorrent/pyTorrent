"""Login, tokens, cross-site protection and error answers of the HTTP API."""
import pytest

from pytorrent import config, create_app, db
from pytorrent.services import auth, rtorrent


@pytest.fixture(scope="module")
def app():
    # The schedulers would run into the other tests of this process.
    patch = pytest.MonkeyPatch()
    for name in ("workers.start_watchdog", "rtorrent_activity.start", "websocket.register_socketio_handlers", "startup_config.schedule_startup_config_apply", "background_automations.start_scheduler", "rss.start_scheduler",
                 "ratio_rules.start_scheduler", "qbittorrent.start_scheduler", "download_planner.start_scheduler", "backup.start_scheduler", "background_cache_warmup.start_scheduler"):
        patch.setattr(f"pytorrent.services.{name}", lambda *args: None)
    application = create_app()
    application.config["TESTING"] = False
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
    yield application
    patch.undo()


@pytest.fixture
def local_login(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLE", True)
    monkeypatch.setattr(auth, "AUTH_PROVIDER", "local")
    auth.login_throttle._failures.clear()
    auth.ensure_admin_user()
    with db.connect() as conn:
        conn.execute("UPDATE users SET password_hash=? WHERE username='admin'", (auth.password_hash("right-password"),))
        conn.execute("DELETE FROM api_tokens")


def login(client, password="right-password", username="admin", **headers):
    return client.post("/api/auth/login", json={"username": username, "password": password}, headers=headers)


def test_no_default_password(app, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLE", True)
    monkeypatch.setattr(auth, "AUTH_PROVIDER", "local")
    with db.connect() as conn:
        conn.execute("DELETE FROM users WHERE username='admin'")
    auth.ensure_admin_user()
    with db.connect() as conn:
        stored = conn.execute("SELECT password_hash FROM users WHERE username='admin'").fetchone()["password_hash"]
    assert not auth.check_password_hash(stored, "admin")
    note = config.DB_PATH.parent / "initial_admin_password.txt"
    assert note.stat().st_mode & 0o077 == 0
    assert auth.check_password_hash(stored, note.read_text().split("password: ")[1].strip())


def test_login_is_slowed_down(app, local_login):
    client = app.test_client()
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    assert login(client).status_code == 429
    # Another person behind the same address is not affected yet.
    assert login(client, "wrong", "someone").status_code == 401


def test_password_change_ends_other_sessions(app, local_login):
    first, second = app.test_client(), app.test_client()
    assert login(first).status_code == 200 and login(second).status_code == 200
    assert second.get("/api/profiles").status_code == 200
    me = first.get("/api/auth/me").get_json()["user"]["id"]
    changed = first.put(f"/api/auth/users/{me}", json={"username": "admin", "role": "admin", "is_active": True, "password": "new-password"})
    assert changed.status_code == 200, changed.get_json()
    assert first.get("/api/profiles").status_code == 200
    assert second.get("/api/profiles").status_code == 401


def test_new_user_needs_a_password_and_reader_sees_no_scgi_address(app, local_login):
    admin = app.test_client()
    login(admin)
    data = {"username": "reader", "role": "user", "is_active": True, "permissions": [{"profile_id": 1, "access_level": "ro"}]}
    assert admin.post("/api/auth/users", json=data).status_code == 400
    assert admin.post("/api/auth/users", json={**data, "password": "reader-password"}).status_code == 200
    assert "scgi://" in admin.get("/api/profiles").get_data(as_text=True)
    reader = app.test_client()
    assert login(reader, "reader-password", "reader").status_code == 200
    for path in ("/api/profiles", "/api/app/status", "/api/connection/diagnostics"):
        assert "127.0.0.1:1" not in reader.get(path).get_data(as_text=True), path
    assert reader.get("/api/profiles/export").status_code == 403


def test_api_token(app, local_login):
    with db.connect() as conn:
        admin = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
    client = app.test_client()
    login(client)
    created = client.post(f"/api/auth/users/{admin}/tokens", json={"name": "test"}).get_json()
    token = created.get("token") if isinstance(created.get("token"), str) else created["token"]["token"]
    client = app.test_client()
    assert client.get("/api/profiles", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.get("/api/profiles", headers={"Authorization": f"Bearer {token[:-1]}x"}).status_code == 401
    with db.connect() as conn:
        assert conn.execute("SELECT token_hash FROM api_tokens").fetchone()["token_hash"].startswith("sha256:")
        conn.execute("UPDATE api_tokens SET token_hash=?", (auth.password_hash(token),))
    assert client.get("/api/profiles", headers={"X-API-Key": token}).status_code == 200
    with db.connect() as conn:
        assert conn.execute("SELECT token_hash FROM api_tokens").fetchone()["token_hash"].startswith("sha256:")


@pytest.mark.parametrize("headers,allowed", [
    ({}, True),
    ({"Origin": "http://localhost"}, True),
    ({"Origin": "https://localhost"}, True),
    ({"Origin": "https://panel.example.com", "X-Forwarded-Host": "panel.example.com"}, True),
    ({"Origin": "https://evil.example.com"}, False),
    ({"Origin": "null"}, False),
    ({"Referer": "https://evil.example.com/x"}, False),
    ({"Sec-Fetch-Site": "cross-site"}, False),
])
def test_foreign_pages_are_blocked_without_login(app, headers, allowed):
    status = app.test_client().post("/api/profiles/1/activate", headers=headers).status_code
    assert (status == 403) is not allowed


def test_trusted_proxy_addresses(app, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_PROXY_TRUSTED_IPS", ["10.0.0.0/8"])
    with app.test_request_context(environ_base={"REMOTE_ADDR": "10.1.2.3"}):
        assert auth._header_sender_trusted()
    with app.test_request_context(environ_base={"REMOTE_ADDR": "192.168.1.5"}):
        assert not auth._header_sender_trusted()


def test_error_answers(app, monkeypatch):
    client = app.test_client()
    assert client.post("/api/profiles", json=[1]).status_code == 400
    assert client.post("/api/torrents/add", json={"uris": 5}).status_code == 400
    answer = client.get(f"/api/torrents/{'A' * 40}/files")
    assert answer.status_code == 503 and answer.get_json()["code"] == "rtorrent_unavailable"
    page = client.get("/")
    assert page.headers["X-Content-Type-Options"] == "nosniff" and "frame-ancestors" in page.headers["Content-Security-Policy"]


def test_zip_stream_ends_with_the_client(monkeypatch):
    import threading
    from pytorrent.routes import _downloads

    monkeypatch.setattr(rtorrent, "iter_remote_file_chunks", lambda *args, **kwargs: (b"x" * 1024 for _ in range(10 ** 9)))
    stream = _downloads.stream_torrent_data_zip({}, [{"path": "a", "size": 0, "remote_path": "/a"}])
    next(stream)
    stream.close()
    for thread in [thread for thread in threading.enumerate() if thread.name == "pytorrent-zip-stream"]:
        thread.join(5)
        assert not thread.is_alive()


def test_requests_do_not_wait_for_a_hung_rtorrent(app, monkeypatch):
    """While the endpoint is failing, the list and the status come from what is already known."""
    from pytorrent.routes import system, torrents

    profile = {"id": 987, "name": "hung", "scgi_url": "scgi://127.0.0.1:9", "is_remote": 0}
    monkeypatch.setattr(torrents, "request_profile", lambda: profile)
    monkeypatch.setattr(system, "request_profile", lambda: profile)
    monkeypatch.setattr(torrents.rtorrent, "endpoint_health", lambda url: {"consecutive_failures": 2, "last_error": "timed out"})
    cache = torrents.torrent_cache
    monkeypatch.setattr(cache, "age_seconds", lambda profile_id: 60.0)
    monkeypatch.setattr(cache, "error", lambda profile_id: "timed out")

    def no_call(*args, **kwargs):
        raise AssertionError("rTorrent must not be called")

    monkeypatch.setattr(cache, "refresh", no_call)
    monkeypatch.setattr(cache, "refresh_if_stale", no_call)
    with app.test_request_context("/api/torrents"):
        assert torrents.torrents().get_json()["error"] == "timed out"
    with app.test_request_context("/api/system/status"):
        answer = system.system_status().get_json()
    assert answer["ok"] is False and answer["code"] == "rtorrent_unavailable"
