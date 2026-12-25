"""qBittorrent compatible API: login, states, share limits, and the calls of Sonarr and Radarr on real instances."""
import io
import threading
import time

import pytest

from live import make_torrent, targets, wait_for
from pytorrent import db
from pytorrent.services import auth, qbittorrent as qbt, rtorrent, workers
from pytorrent.services.torrent_cache import torrent_cache
from test_security import app, local_login  # noqa: F401

TARGETS = targets()
ROW = {"hash": "A" * 40, "name": "Show", "state": 1, "active": 1, "complete": 0, "hashing": 0, "size": 100, "completed_bytes": 50, "path": "/dl/", "label": "tv", "ratio": 0.5}


@pytest.fixture
def cached(monkeypatch):
    rows = []
    monkeypatch.setattr(torrent_cache, "is_stale", lambda *args: False)
    monkeypatch.setattr(torrent_cache, "age_seconds", lambda *args: 1.0)
    monkeypatch.setattr(torrent_cache, "snapshot", lambda *args: list(rows))
    monkeypatch.setattr(torrent_cache, "refresh_if_stale", lambda *args: {"ok": True})
    db.init_db()
    with db.connect() as conn:
        for table in ("qbt_torrents", "qbt_categories", "labels", "jobs", "ratio_assignments"):
            conn.execute(f"DELETE FROM {table}")
    return rows


# --- Login ---

def qbt_login(client, username="admin", password="right-password", **headers):
    return client.post("/api/v2/auth/login", data={"username": username, "password": password}, headers=headers)


def test_login_answers_like_qbittorrent(app, local_login):
    client = app.test_client()
    # Sonarr tells a missing API (404) from a missing login (403).
    assert client.get("/api/v2/app/webapiVersion").status_code == 403
    assert client.get("/api/v2/app/unknown").status_code == 404
    refused = qbt_login(client, password="wrong")
    assert (refused.status_code, refused.data) == (200, b"Fails.")
    accepted = qbt_login(client)
    assert accepted.data == b"Ok." and accepted.headers["Set-Cookie"].startswith("SID=") and "HttpOnly" in accepted.headers["Set-Cookie"]
    assert client.get("/api/v2/app/webapiVersion").data == b"2.9.3"
    assert client.get("/qbt/1/api/v2/app/version").data == b"v4.6.7"
    assert client.get("/qbt/99/api/v2/app/version").status_code == 404
    # The cookie of this API does not open the rest of pyTorrent.
    assert client.get("/api/profiles").status_code == 401
    assert client.post("/api/v2/torrents/createCategory", data={"category": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
    client.post("/api/v2/auth/logout")
    assert client.get("/api/v2/app/version").status_code == 403


def test_login_is_slowed_down_and_ends_with_the_password(app, local_login):
    client = app.test_client()
    qbt_login(client)
    with db.connect() as conn:
        conn.execute("UPDATE users SET password_hash=? WHERE username='admin'", (auth.password_hash("other"),))
    assert client.get("/api/v2/app/version").status_code == 403
    for _ in range(5):
        qbt_login(client, password="wrong")
    assert qbt_login(client, password="other").status_code == 403


def test_api_token_as_key_or_password(app, local_login, monkeypatch):
    with db.connect() as conn:
        user_id = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
    browser = app.test_client()
    browser.post("/api/auth/login", json={"username": "admin", "password": "right-password"})
    created = browser.post(f"/api/auth/users/{user_id}/tokens", json={"name": "sonarr"}).get_json()
    token = created.get("token") if isinstance(created.get("token"), str) else created["token"]["token"]
    client = app.test_client()
    assert client.get("/api/v2/app/version", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    # Accounts behind a login proxy have no password here, so the token takes its place.
    monkeypatch.setattr(auth, "AUTH_PROVIDER", "authelia")
    assert qbt_login(client, "anything", token).data == b"Ok."
    assert client.get("/api/v2/app/version").status_code == 200
    with db.connect() as conn:
        conn.execute("UPDATE api_tokens SET revoked_at=?", (db.utcnow(),))
    assert client.get("/api/v2/app/version").status_code == 403


def test_reader_cannot_change_anything(app, local_login, cached):
    with db.connect() as conn:
        conn.execute("DELETE FROM users WHERE username='qbt-reader'")
        user_id = conn.execute("INSERT INTO users(username,password_hash,role,is_active,created_at,updated_at) VALUES('qbt-reader',?,'user',1,?,?)", (auth.password_hash("pw-reader"), db.utcnow(), db.utcnow())).lastrowid
    client = app.test_client()
    qbt_login(client, "qbt-reader", "pw-reader")
    assert client.get("/qbt/1/api/v2/torrents/info").status_code == 404
    with db.connect() as conn:
        conn.execute("INSERT INTO user_profile_permissions(user_id,profile_id,access_level,created_at,updated_at) VALUES(?,1,'ro',?,?)", (user_id, db.utcnow(), db.utcnow()))
    assert client.get("/qbt/1/api/v2/torrents/info").status_code == 200
    changes = [rule.rule for rule in app.url_map.iter_rules() if rule.endpoint.startswith("qbittorrent.") and rule.methods <= {"POST", "OPTIONS"} and "/auth/" not in rule.rule]
    assert len(changes) > 30
    for rule in changes:
        assert client.post(rule.replace("<int:profile_id>", "1"), data={"hashes": "a" * 40}).status_code == 403, rule


# --- Translation ---

@pytest.mark.parametrize("changes,state", [
    ({"down_rate": 5}, "downloading"), ({}, "stalledDL"), ({"state": 0, "active": 0}, "pausedDL"), ({"active": 0}, "pausedDL"),
    ({"state": 0, "active": 0, "queued": True}, "queuedDL"), ({"state": 0, "active": 0, "label": "tv, Stalled"}, "stalledDL"),
    ({"hashing": 1}, "checkingDL"), ({"hashing": 1, "complete": 1}, "checkingUP"), ({"status": "Error"}, "error"),
    ({"complete": 1}, "stalledUP"), ({"complete": 1, "up_rate": 5}, "uploading"), ({"complete": 1, "state": 0, "active": 0}, "pausedUP"),
    ({"name": "A" * 40 + ".meta", "complete": 1}, "metaDL"),
])
def test_states(changes, state):
    from pytorrent.config import SMART_QUEUE_STALLED_LABEL
    changes = {key: value.replace("Stalled", SMART_QUEUE_STALLED_LABEL) if key == "label" else value for key, value in changes.items()}
    assert qbt.torrent_state({**ROW, **changes}) == state


def test_list_fields_and_filters(app, cached):
    cached += [
        {**ROW, "label": "tv, film", "completed_bytes": 100},
        {**ROW, "hash": "B" * 40, "name": "Movie", "file_name": "Movie.2020", "complete": 1, "completed_bytes": 100, "label": "movies", "completed_at": int(time.time()) - 3600},
    ]
    client = app.test_client()
    show, movie = client.get("/api/v2/torrents/info").get_json()
    assert show["hash"] == "a" * 40 and show["category"] == "tv" and show["tags"] == "film" and show["eta"] == 8640000
    assert show["progress"] < 1 and movie["progress"] == 1
    # Sonarr refuses to import when both paths are the same.
    assert (movie["save_path"], movie["content_path"]) == ("/dl", "/dl/Movie.2020")
    assert 3590 < movie["seeding_time"] < 3700 and movie["ratio_limit"] == -2
    assert [t["name"] for t in client.get("/api/v2/torrents/info?category=movies").get_json()] == ["Movie"]
    assert [t["name"] for t in client.get("/api/v2/torrents/info?filter=downloading").get_json()] == ["Show"]
    assert [t["name"] for t in client.get(f"/api/v2/torrents/info?hashes={'b' * 40}|{'c' * 40}").get_json()] == ["Movie"]
    assert [t["name"] for t in client.get("/api/v2/torrents/info?sort=name&limit=1").get_json()] == ["Movie"]
    assert client.get(f"/api/v2/torrents/properties?hash={'c' * 40}").status_code == 404
    assert set(client.get("/api/v2/sync/maindata").get_json()["torrents"]) == {"a" * 40, "b" * 40}
    client.post("/api/v2/torrents/createCategory", data={"category": "film", "savePath": "films"})
    assert client.get("/api/v2/torrents/info?category=film").get_json()[0]["tags"] == "tv"


def test_unknown_list_is_an_error_and_not_an_empty_list(app, monkeypatch):
    monkeypatch.setattr(torrent_cache, "age_seconds", lambda *args: None)
    monkeypatch.setattr(torrent_cache, "refresh_if_stale", lambda *args: {"ok": False})
    assert app.test_client().get("/api/v2/torrents/info").status_code == 503


def test_categories(app, cached):
    client = app.test_client()
    assert client.post("/api/v2/torrents/createCategory", data={"category": "tv-sonarr"}).status_code == 200
    assert client.post("/api/v2/torrents/createCategory", data={"category": "tv-sonarr"}).status_code == 409
    assert client.post("/api/v2/torrents/createCategory", data={"category": "a, b"}).status_code == 400
    assert client.get("/api/v2/torrents/categories").get_json() == {"tv-sonarr": {"name": "tv-sonarr", "savePath": ""}}
    client.post("/api/v2/torrents/editCategory", data={"category": "tv-sonarr", "savePath": "/tv"})
    assert qbt.category_path({"id": 1}, "tv-sonarr") == "/tv"
    client.post("/api/v2/torrents/removeCategories", data={"categories": "tv-sonarr"})
    assert client.get("/api/v2/torrents/categories").get_json() == {}


def test_magnet_hash():
    assert qbt.magnet_info("magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=A+b%2Bc") == ("AB" * 20, "A b+c")
    assert qbt.magnet_info("magnet:?xt=urn:btih:" + "A" * 32)[0] == "0" * 40
    assert qbt.magnet_info("magnet:?xt=urn:btmh:1220abcd") == ("", "")


# --- Share limits ---

def test_share_limits(cached, monkeypatch):
    now = int(time.time())
    limits = {"ratio_limit": -2, "seeding_time_limit": -2, "inactive_seeding_time_limit": -2}
    done = {**ROW, "complete": 1, "completed_at": now - 600, "last_activity": now - 300, "ratio": 1.0}
    assert not qbt.limit_reached(done, limits)
    assert qbt.limit_reached(done, {**limits, "ratio_limit": 1})
    assert not qbt.limit_reached({**done, "complete": 0}, {**limits, "ratio_limit": 0})
    assert qbt.limit_reached(done, {**limits, "seeding_time_limit": 10}) and not qbt.limit_reached(done, {**limits, "seeding_time_limit": 11})
    assert qbt.limit_reached(done, {**limits, "inactive_seeding_time_limit": 4}) and not qbt.limit_reached(done, {**limits, "inactive_seeding_time_limit": 6})
    assert not qbt.limit_reached({**done, "completed_at": 0}, {**limits, "seeding_time_limit": 0})

    jobs = []
    monkeypatch.setattr(qbt, "enqueue", lambda action, profile_id, payload, **kwargs: jobs.append((action, payload["hashes"])) or f"job-{len(jobs)}")
    cached.append(done)
    qbt.set_limits(1, [ROW["hash"]], {"ratio_limit": 1})
    assert qbt.check_limits({"id": 1}) == [ROW["hash"]]
    # Somebody who starts it again wants to seed longer.
    assert qbt.check_limits({"id": 1}) == [] and jobs == [("stop", [ROW["hash"]])]
    qbt.set_limits(1, [ROW["hash"]], {"ratio_limit": 0.5})
    assert qbt.check_limits({"id": 1}) == [ROW["hash"]]
    cached.clear()
    qbt.check_limits({"id": 1})
    with db.connect() as conn:
        assert conn.execute("SELECT missing_since FROM qbt_torrents").fetchone()["missing_since"]
        conn.execute("UPDATE qbt_torrents SET missing_since=1")
    qbt.check_limits({"id": 1})
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM qbt_torrents").fetchone()


# --- Real instances ---

@pytest.fixture(params=TARGETS, ids=[item[0] for item in TARGETS])
def live(request, app, monkeypatch):
    _name, url, directory = request.param
    db.init_db()
    with db.connect() as conn:
        conn.execute("UPDATE rtorrent_profiles SET scgi_url=? WHERE id=1", (url,))
        for table in ("qbt_torrents", "qbt_categories", "labels", "jobs", "smart_queue_exclusions"):
            conn.execute(f"DELETE FROM {table}")
    torrent_cache.clear_profile(1)
    qbt._settings.clear()
    profile = {"id": 1, "user_id": 1, "scgi_url": url, "timeout_seconds": 5, "name": "test"}
    added = []
    # A late refresh would read the list of the previous instance into the same profile.
    # The scheduler thread is off in tests, so the jobs of this API are started here.
    ended = threading.Event()

    def start_jobs():
        while not ended.wait(0.03):
            workers._start_ready_jobs()

    scheduler = threading.Thread(target=start_jobs, daemon=True)
    scheduler.start()
    yield app.test_client(), directory / "qbt", profile, added
    for h in added:
        try:
            rtorrent.client_for(profile).call("d.erase", h)
        except Exception:
            pass
    wait_for(lambda: not workers._runners)
    ended.set()
    scheduler.join()
    torrent_cache.clear_profile(1)


def test_first_list_is_waited_for(app, monkeypatch):
    """Sonarr asks while the poller is still reading the list for the first time."""
    reading = threading.Event()

    def slow_list(profile):
        reading.set()
        time.sleep(0.5)
        return [{"hash": "A" * 40, "name": "x"}]

    monkeypatch.setattr(rtorrent, "list_torrents", slow_list)
    monkeypatch.setattr(rtorrent, "apply_post_check_policy", lambda *args: [])
    profile = {"id": 9301, "scgi_url": "scgi://127.0.0.1:1", "name": "slow"}
    poller = threading.Thread(target=torrent_cache.refresh, args=(profile,))
    poller.start()
    try:
        assert reading.wait(5)
        assert list(qbt.cached_rows(profile)) == ["A" * 40]
    finally:
        poller.join()
        torrent_cache.clear_profile(9301)


def info(client, h, **query):
    return next((t for t in client.get("/api/v2/torrents/info", query_string=query).get_json() if t["hash"] == h.lower()), None)


def test_the_way_of_sonarr_and_radarr(live):
    client, directory, profile, added = live
    prefs = client.get("/api/v2/app/preferences").get_json()
    assert prefs["save_path"].startswith("/") and prefs["dht"] is False and not prefs["max_ratio_enabled"]
    assert client.post("/api/v2/torrents/createCategory", data={"category": "tv", "savePath": str(directory)}).status_code == 200
    client.post("/api/v2/torrents/createCategory", data={"category": "tv-imported"})
    for multi in (False, True):
        name = f"qbt-{multi}-{time.time_ns()}"
        raw, h = make_torrent(directory, name, 1024 * 1024, multi)
        added.append(h)
        answer = client.post("/api/v2/torrents/add", data={
            "torrents": (io.BytesIO(raw), "x.torrent"), "category": "tv", "paused": "false", "ratioLimit": "0", "seedingTimeLimit": "60",
            "firstLastPiecePrio": "true",
        }, content_type="multipart/form-data")
        assert answer.data == b"Ok."
        # The next calls follow at once and must find the torrent.
        assert client.get(f"/api/v2/torrents/properties?hash={h.lower()}").get_json()["save_path"] == str(directory)
        assert client.post("/api/v2/torrents/topPrio", data={"hashes": h.lower()}).status_code == 200
        assert rtorrent.client_for(profile).call("d.priority", h) == 3
        assert client.post("/api/v2/torrents/setForceStart", data={"hashes": h.lower(), "value": "true"}).status_code == 200
        rtorrent.action(profile, [h], "recheck")
        assert wait_for(lambda: (torrent_cache.refresh(profile), (info(client, h, category="tv") or {}).get("progress"))[1] == 1, 20)
        item = info(client, h, category="tv")
        assert item["content_path"] == str(directory / name) and item["ratio_limit"] == 0 and item["seeding_time_limit"] == 60 and item["force_start"]
        files = client.get(f"/api/v2/torrents/files?hash={h.lower()}").get_json()
        assert [f["name"] for f in files] == ([f"{name}/a.bin", f"{name}/sub/b.bin"] if multi else [name])
        assert client.get(f"/api/v2/torrents/trackers?hash={h.lower()}").get_json()[0]["url"].startswith("http://127.0.0.1")
        # Import finished: another category, then the limit stops it and the program removes it with its data.
        client.post("/api/v2/torrents/setCategory", data={"hashes": h.lower(), "category": "tv-imported"})
        assert rtorrent.client_for(profile).call("d.custom1", h) == "tv-imported"
        assert wait_for(lambda: (torrent_cache.refresh(profile), info(client, h)["state"])[1] == "forcedUP", 20)
        # The application checks every minute, so a torrent that is just changing its state waits for the next check.
        assert wait_for(lambda: (torrent_cache.refresh(profile), qbt.check_limits(profile))[1] == [h]), (torrent_cache.snapshot(1), qbt._stored(1))
        assert wait_for(lambda: (torrent_cache.refresh(profile), info(client, h)["state"])[1] == "pausedUP", 20)
        assert client.post("/api/v2/torrents/delete", data={"hashes": h.lower(), "deleteFiles": "true"}).status_code == 200
        assert wait_for(lambda: not (directory / name).exists())
        assert wait_for(lambda: info(client, h) is None)
        assert client.get(f"/api/v2/torrents/properties?hash={h.lower()}").status_code == 404


def test_magnet_and_labels(live):
    client, directory, profile, added = live
    h = f"{time.time_ns():040x}".upper()
    added.append(h)
    assert client.post("/api/v2/torrents/add", data={"urls": f"magnet:?xt=urn:btih:{h}&dn=My+Show&tr=http%3A%2F%2F127.0.0.1%3A1%2Fa", "category": "tv", "paused": "false"}).data == b"Ok."
    torrent_cache.refresh(profile)
    item = info(client, h, category="tv")
    assert (item["name"], item["state"], item["size"], item["progress"]) == ("My Show", "metaDL", 0, 0)
    assert client.get(f"/api/v2/torrents/files?hash={h.lower()}").get_json() == []
    # The marks of Smart Queue and other labels stay when the category changes.
    from pytorrent.config import SMART_QUEUE_LABEL
    client.post("/api/v2/torrents/addTags", data={"hashes": h, "tags": "hd,new"})
    rtorrent.client_for(profile).call("d.custom1.set", h, f"tv, {SMART_QUEUE_LABEL}, hd, new")
    client.post("/api/v2/torrents/createCategory", data={"category": "other"})
    client.post("/api/v2/torrents/setCategory", data={"hashes": h, "category": "other"})
    client.post("/api/v2/torrents/removeTags", data={"hashes": h, "tags": "hd"})
    assert rtorrent.client_for(profile).call("d.custom1", h) == f"other, {SMART_QUEUE_LABEL}, new"
    assert client.post("/api/v2/torrents/setCategory", data={"hashes": h, "category": "missing"}).status_code == 409
    client.post("/api/v2/torrents/delete", data={"hashes": h})
    assert wait_for(lambda: info(client, h) is None)


def test_refused_additions(live):
    client, directory, _profile, _added = live
    assert client.post("/api/v2/torrents/add", data={"torrents": (io.BytesIO(b"nonsense"), "x.torrent")}, content_type="multipart/form-data").status_code == 415
    assert client.post("/api/v2/torrents/add", data={"urls": "/etc/passwd"}).status_code == 400
    assert client.post("/api/v2/torrents/delete", data={"hashes": "all", "deleteFiles": "true"}).status_code == 400


def test_addition_waits_for_a_rtorrent_that_does_not_answer(live):
    client, directory, profile, added = live
    client.get("/api/v2/app/preferences")
    torrent_cache.refresh(profile)
    raw, h = make_torrent(directory, f"qbt-late-{time.time_ns()}", 256 * 1024)
    added.append(h)
    with db.connect() as conn:
        conn.execute("UPDATE rtorrent_profiles SET scgi_url='scgi://127.0.0.1:1' WHERE id=1")
    try:
        answer = client.post("/api/v2/torrents/add", data={"torrents": (io.BytesIO(raw), "x.torrent"), "category": "tv"}, content_type="multipart/form-data")
        assert answer.data == b"Ok.", answer.data
        assert info(client, h, category="tv")["state"] == "queuedDL"
    finally:
        with db.connect() as conn:
            conn.execute("UPDATE rtorrent_profiles SET scgi_url=? WHERE id=1", (profile["scgi_url"],))
    client.post("/api/v2/torrents/delete", data={"hashes": h.lower()})
    assert wait_for(lambda: info(client, h) is None)


def test_missing_directories_are_created(live):
    client, directory, profile, added = live
    target = directory / f"new-{time.time_ns()}" / "deep dir"
    raw, h = make_torrent(directory, f"qbt-dir-{time.time_ns()}", 256 * 1024, True, write=False)
    added.append(h)
    answer = client.post("/api/v2/torrents/add", data={"torrents": (io.BytesIO(raw), "x.torrent"), "savepath": str(target)}, content_type="multipart/form-data")
    assert answer.data == b"Ok.", answer.data
    assert wait_for(lambda: rtorrent.client_for(profile).call("d.is_active", h) == 1, 5)
    assert info(client, h)["save_path"] == str(target)
