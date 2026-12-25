"""Suggested settings, grouped torrent problems and alerts."""
import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from pytorrent import db
from pytorrent.services import alerts, operation_logs, safe_http, torrent_problems
from pytorrent.services.rtorrent import tuning
from pytorrent.services.rtorrent.config import RTORRENT_CONFIG_FIELDS, SESSION_SAVE_KEY
from test_security import app, local_login, login  # noqa: F401

FACTS = {
    "known": True, "file_limit": 65536, "root": False, "cpus": 8, "memory": 16 * tuning.GIB, "scgi_public": False,
    "rmem_max": 212992, "wmem_max": 212992, "tcp_rmem_max": 6291456, "tcp_wmem_max": 4194304, "session_rotational": False, "download_rotational": True,
    "session_size": 10 * tuning.GIB, "session_free": 5 * tuning.GIB, "download_size": 1000 * tuning.GIB, "download_free": 500 * tuning.GIB,
}
CURRENT = {field["key"]: {"value": "1", "name": field["key"]} for field in RTORRENT_CONFIG_FIELDS}


# --- Suggested settings ---

def test_every_preset_uses_known_settings_and_fits_the_file_limit():
    known = {field["key"] for field in RTORRENT_CONFIG_FIELDS}
    for limit in (4096, 65536, 1048576):
        for preset in tuning.PRESETS.values():
            assert set(preset["values"]) <= known
            changes = {item["key"]: int(item["suggested"]) for item in tuning._changes(preset, {**FACTS, "file_limit": limit}, CURRENT, False)}
            assert changes["network.max_open_files"] + changes["network.max_open_sockets"] < limit - 500
            assert changes["throttle.min_peers.normal"] <= changes["throttle.max_peers.normal"]
            assert changes["throttle.min_peers.seed"] <= changes["throttle.max_peers.seed"]


def test_limits_are_left_alone_when_the_machine_is_too_small_or_unknown():
    preset = tuning.PRESETS["high_speed"]
    for facts, own_split in (({**FACTS, "file_limit": 1024}, False), ({**FACTS, "file_limit": 0}, False), (FACTS, True)):
        keys = {item["key"] for item in tuning._changes(preset, facts, CURRENT, own_split)}
        assert not keys & {"network.max_open_files", "network.max_open_sockets"}
    assert "pieces.memory.max" not in {item["key"] for item in tuning._changes(preset, {**FACTS, "memory": 0}, CURRENT, False)}


def test_recommended_preset():
    assert tuning.recommended_preset(FACTS, 100)[0] == "balanced"
    assert tuning.recommended_preset(FACTS, 30000)[0] == "many_torrents"
    assert tuning.recommended_preset({**FACTS, "memory": tuning.GIB}, 30000)[0] == "low_memory"


def test_server_checks():
    def titles(**facts):
        return [item["title"] for item in tuning.server_checks({**FACTS, **facts}, CURRENT | {SESSION_SAVE_KEY: {"value": "3600"}}, 30000)]
    assert titles(tcp_rmem_max=2 ** 25, tcp_wmem_max=2 ** 25) == []
    assert titles(scgi_public=True, file_limit=1024)[0] == "SCGI is open on all network addresses"
    assert any("1024 files" in title for title in titles(file_limit=1024))
    assert "The session is on a hard disk" in titles(session_rotational=True)
    assert tuning.server_checks({"known": False}, {}, 0)[0]["level"] == "info"


# --- Problems ---

def test_problems_are_grouped(app, monkeypatch):
    rows = [{"hash": f"{i:040X}", "name": f"t{i}", "status": "Seeding", "message": f"Tracker: [Timed out after {10000 + i} ms]"} for i in range(500)]
    rows += [{"hash": "A" * 40, "name": "gone", "status": "Seeding", "message": 'Tracker: [Failure reason "Unregistered torrent"]'},
             {"hash": "B" * 40, "name": "disk", "status": "Error", "message": "No space left on device"},
             {"hash": "D" * 40, "name": "damaged", "status": "Missing data", "message": ""},
             {"hash": "C" * 40, "name": "fine", "status": "Seeding", "message": ""}]
    monkeypatch.setattr(torrent_problems.torrent_cache, "snapshot", lambda profile_id: rows)
    result = torrent_problems.summary(1)
    assert [(group["kind"], group["count"]) for group in result["groups"]] == [("storage", 1), ("missing", 1), ("deleted", 1), ("connection", 500)]
    assert result["torrent_count"] == 503
    response = app.test_client().get("/api/torrents/problems?profile_id=1")
    assert response.get_json()["problems"]["group_count"] == 4


@pytest.mark.parametrize("message, kind", [
    ("Tracker: [Failure reason \"Torrent is not authorized for use on this tracker\"]", "deleted"),
    ("Tracker: [Failure reason \"Invalid passkey\"]", "access"),
    ("Tracker: [Failure reason \"You have too many active torrents\"]", "limit"),
    ("Tracker: [Couldn't resolve host name]", "connection"),
    ("Tracker: [Hello]", "other"), ("Download registered as completed, but hash check returned unfinished chunks.", ""), ("", ""),
])
def test_problem_kinds(message, kind):
    assert torrent_problems.classify("Seeding", message) == kind


# --- Alerts ---

@pytest.fixture
def receiver(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        status = 200

        def do_POST(self):
            requests.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(Handler.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(alerts, "ALERTS_ALLOW_PRIVATE", True)
    # Nothing is sent by the background thread, so a test decides when time passes.
    monkeypatch.setattr(alerts, "_run", lambda: None)
    alerts._pending.clear()
    alerts._deliveries.clear()
    with db.connect() as conn:
        conn.execute("DELETE FROM alert_targets")
    yield f"http://127.0.0.1:{server.server_port}", requests, Handler
    server.shutdown()


def test_many_events_are_one_signed_message(app, receiver):
    url, requests, _handler = receiver
    alerts.save_target(1, {"kind": "webhook", "url": f"{url}/hook", "secret": "key", "events": ["completed"]})
    names = [{"hash": f"{i:040X}", "progress": 100} for i in range(1000)]
    old = {row["hash"]: {"name": f"t{i}", "progress": 50} for i, row in enumerate(names)}
    operation_logs.record_cache_diff(1, [], [], names, old)
    assert not requests
    alerts._collect(alerts.time.monotonic() + 60)
    alerts._deliver(alerts.time.monotonic() + 60)
    assert len(requests) == 1
    path, headers, body = requests[0]
    message = json.loads(body)
    assert path == "/hook" and message["count"] == 1000 and message["items"][0] == "t0" and "990 more" in message["text"]
    assert headers["X-PyTorrent-Signature"] == "sha256=" + hmac.new(b"key", body, hashlib.sha256).hexdigest()


def test_failed_delivery_is_repeated_and_shown(app, receiver):
    url, requests, handler = receiver
    handler.status = 500
    target = alerts.save_target(1, {"kind": "ntfy", "url": f"{url}/topic", "secret": "tk_secret", "events": ["rtorrent_down"]})
    alerts.report(1, "rtorrent_down", ["down"])
    alerts._collect(alerts.time.monotonic() + 60)
    now = alerts.time.monotonic()
    for _ in range(10):
        now += 1000
        alerts._deliver(now)
    assert len(requests) == 1 + len(alerts.RETRY_SECONDS)
    shown = alerts.list_targets(1)[0]
    assert shown["last_error"] == "The service answered with status 500" and shown["last_sent_at"] is None
    handler.status = 200
    assert alerts.send_test(1, target["id"])["last_error"] == ""
    assert requests[-1][1]["Authorization"] == "Bearer tk_secret"


def test_pushover_message_is_cut_and_a_refused_one_is_not_repeated(app, monkeypatch):
    sent, status = [], [200]
    monkeypatch.setattr(alerts.safe_http, "post", lambda url, body, **_kwargs: sent.append((url, json.loads(body))) or status[0])
    monkeypatch.setattr(alerts, "_run", lambda: None)
    alerts._pending.clear()
    alerts._deliveries.clear()
    with db.connect() as conn:
        conn.execute("DELETE FROM alert_targets")
    alerts.save_target(1, {"kind": "pushover", "secret": "a" * 30, "recipient": "u" * 30, "events": ["completed", "disk_full"]})
    alerts.report(1, "completed", ["ż" * 290] * 9)
    alerts.report(1, "disk_full", ["full"])
    now = alerts.time.monotonic() + 60
    alerts._collect(now)
    alerts._deliver(now)
    assert {url for url, _body in sent} == {"https://api.pushover.net/1/messages.json"}
    assert [(body["token"], body["user"], body["priority"], len(body["message"])) for _url, body in sent] == [("a" * 30, "u" * 30, 0, 1024), ("a" * 30, "u" * 30, 1, 4)]
    status[0] = 400
    alerts.report(1, "completed", ["x"])
    alerts._collect(now + 60)
    alerts._deliver(now + 60)
    assert not alerts._deliveries and "user key" in alerts.list_targets(1)[0]["last_error"]


def test_secrets_stay_on_the_server(app, receiver):
    url, _requests, _handler = receiver
    target = alerts.save_target(1, {"kind": "webhook", "url": f"{url}/private-path", "secret": "hidden", "events": ["completed"]})
    text = json.dumps(app.test_client().get("/api/alerts?profile_id=1").get_json())
    assert "hidden" not in text and "private-path" not in text
    # Without new values the stored ones stay, but a stored token never goes to a new address.
    alerts.save_target(1, {"kind": "webhook", "events": ["completed"], "name": "n"}, target_id=target["id"])
    assert alerts._row(1, target["id"])["secret"] == "hidden"
    with pytest.raises(ValueError, match="token again"):
        alerts.save_target(1, {"kind": "webhook", "url": f"{url}/other", "events": ["completed"]}, target_id=target["id"])
    with pytest.raises(ValueError):
        alerts.save_target(2, {"kind": "webhook", "events": ["completed"]}, target_id=target["id"])


@pytest.mark.parametrize("data", [
    {"kind": "webhook", "url": "http://127.0.0.1/x"}, {"kind": "webhook", "url": "http://169.254.169.254/latest"}, {"kind": "webhook", "url": "file:///etc/passwd"},
    {"kind": "discord", "url": "https://example.com/api/webhooks/1"}, {"kind": "webhook", "url": "http://100.64.0.1/"}, {"kind": "webhook", "url": "http://[::ffff:127.0.0.1]/"},
    {"kind": "ntfy", "url": "https://ntfy.sh/a", "secret": "a\r\nX: y"}, {"kind": "telegram", "secret": "x/../y", "recipient": "1"},
    {"kind": "telegram", "secret": "123:" + "a" * 35, "recipient": "a b"}, {"kind": "nope"},
    {"kind": "pushover", "secret": "a" * 29, "recipient": "u" * 30}, {"kind": "pushover", "secret": "a" * 30},
])
def test_unsafe_targets_are_refused(app, data):
    with pytest.raises(ValueError):
        alerts.save_target(1, {**data, "events": ["completed"]})


def test_link_local_is_refused_even_with_private_addresses():
    with pytest.raises(PermissionError):
        safe_http.validate_url("http://169.254.169.254/", allow_private=True)


def test_only_writers_see_alerts(app, local_login):
    with db.connect() as conn:
        conn.execute("DELETE FROM users WHERE username='alert-reader'")
        user_id = conn.execute("INSERT INTO users(username,password_hash,role,is_active,created_at,updated_at) VALUES('alert-reader',?,'user',1,?,?)",
                               (alerts_hash("reader-password"), db.utcnow(), db.utcnow())).lastrowid
        conn.execute("INSERT INTO user_profile_permissions(user_id,profile_id,access_level,created_at,updated_at) VALUES(?,1,'ro',?,?)", (user_id, db.utcnow(), db.utcnow()))
    reader = app.test_client()
    assert reader.get("/api/alerts?profile_id=1").status_code == 401
    assert login(reader, "reader-password", "alert-reader").status_code == 200
    assert reader.get("/api/alerts?profile_id=1").status_code == 403
    assert reader.post("/api/alerts", json={"profile_id": 1}).status_code == 403
    assert reader.get("/api/torrents/problems?profile_id=1").status_code == 200


def alerts_hash(password):
    from pytorrent.services import auth
    return auth.password_hash(password)


def test_disk_failure_does_not_flood_the_log(app):
    rows = [{"hash": f"{i:040X}", "status": "Error", "message": "Input/output error"} for i in range(300)]
    with db.connect() as conn:
        conn.execute("DELETE FROM operation_logs")
    operation_logs.record_cache_diff(1, [], [], rows, {row["hash"]: {"name": "t", "status": "Seeding"} for row in rows})
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM operation_logs WHERE event_type='torrent_error'").fetchone()["n"] == operation_logs.MAX_ERROR_ROWS + 1


def test_exceptions_of_many_torrents_are_saved_in_one_request(app):
    from pytorrent.services import smart_queue
    client = app.test_client()
    url = "/api/smart-queue/exclusion"
    saved = client.post(url, json={"profile_id": 1, "hashes": ["A" * 40, "B" * 40, "A" * 40, ""], "excluded": True}).get_json()
    assert {row["torrent_hash"] for row in saved["exclusions"]} == {"A" * 40, "B" * 40}
    left = client.post(url, json={"profile_id": 1, "hash": "A" * 40, "excluded": False}).get_json()
    assert [row["torrent_hash"] for row in left["exclusions"]] == ["B" * 40]
    assert client.post(url, json={"profile_id": 1, "hashes": []}).status_code == 400
    smart_queue.set_exclusions(1, ["B" * 40], False)
