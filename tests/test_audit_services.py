"""Folder index, metrics, retention, backups, torrent files and slow downloads."""
import socket
import threading
import time

import pytest

from pytorrent import db
from pytorrent.routes import system as system_routes
from pytorrent.services import backup, prometheus_metrics, retention, safe_http, torrent_creator, torrent_meta, torrent_summary, tracker_cache


@pytest.fixture
def profile():
    db.init_db()
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
        for table in ("tracker_summary_cache", "app_backups", "rss_history", "ratio_history", "profile_speed_limits"):
            conn.execute(f"DELETE FROM {table}")
    return {"id": 1, "user_id": 1, "name": "test", "scgi_url": "scgi://127.0.0.1:1"}


def test_folder_with_torrents_is_found_next_to_a_similar_name():
    index = sorted(["/data/a-b", "/data/a/x", "/data/c"])
    assert system_routes._path_index_contains(index, "/data/a")
    assert system_routes._path_index_contains(index, "/data/c")
    assert not system_routes._path_index_contains(index, "/data/a/y")
    assert not system_routes._path_index_contains(index, "/dat")


def test_summary_counts_a_torrent_once_per_group():
    rows = [
        {"status": "Seeding", "size": 10, "completed_bytes": 10, "message": "Tracker: [Timed out]"},
        {"status": "Downloading", "size": 10, "completed_bytes": 5},
        {"status": "Error", "size": 5, "completed_bytes": 0, "message": "Timed out"},
    ]
    filters = torrent_summary.build_summary(rows)["filters"]
    assert filters["all"]["count"] == 3 and filters["all"]["size"] == 25
    assert filters["seeding"]["count"] == 1 and filters["downloading"]["progress_percent"] == 50.0
    assert filters["error"]["count"] == 2


def test_metric_samples_of_all_profiles_are_in_one_group():
    text = prometheus_metrics._PrometheusText()
    for number in (1, 2):
        text.gauge("first", "First.", number, {"profile": str(number)})
        text.gauge("second", "Second.", number, {"profile": str(number)})
    names = [line.split("{")[0] for line in text.render().splitlines() if not line.startswith("#")]
    assert names == ["first", "first", "second", "second"]


def test_history_is_cleaned_but_added_rss_items_are_remembered(profile):
    ancient = "2020-01-01T00:00:00+00:00"
    now = retention.datetime.now(retention.timezone.utc)
    old = (now - retention.timedelta(days=300)).isoformat(timespec="seconds")
    with db.connect() as conn:
        for number, (status, created) in enumerate([("added", old), ("failed", old), ("added", ancient), ("failed", db.utcnow())]):
            conn.execute("INSERT INTO rss_history(profile_id,rule_id,title,link,status,created_at) VALUES(1,1,?,?,?,?)", (str(number), f"http://x/{number}", status, created))
        conn.execute("INSERT INTO ratio_history(user_id,profile_id,torrent_hash,action,status,created_at) VALUES(1,1,'A','stop','done',?)", (ancient,))
    retention.cleanup(force=True)
    with db.connect() as conn:
        assert [row["title"] for row in conn.execute("SELECT title FROM rss_history ORDER BY id").fetchall()] == ["0", "3"]
        assert conn.execute("SELECT COUNT(*) AS n FROM ratio_history").fetchone()["n"] == 0


def test_backup_keeps_speed_limits_and_leaves_unknown_tables_alone(profile):
    def limits():
        with db.connect() as conn:
            return [row["down_limit"] for row in conn.execute("SELECT down_limit FROM profile_speed_limits WHERE profile_id=1").fetchall()]

    def set_limit(value):
        with db.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO profile_speed_limits(profile_id,down_limit,up_limit,created_at,updated_at) VALUES(1,?,0,?,?)", (value, db.utcnow(), db.utcnow()))

    set_limit(100)
    saved = backup.create_profile_backup("one", 1, 1)
    set_limit(200)
    backup.restore_profile_backup(saved["id"], 1, 1)
    assert limits() == [100]
    with db.connect() as conn:
        conn.execute("UPDATE app_backups SET payload_json=json_remove(payload_json,'$.tables.profile_speed_limits') WHERE id=?", (saved["id"],))
    set_limit(300)
    backup.restore_profile_backup(saved["id"], 1, 1)
    assert limits() == [300]


def test_backup_preview_hides_addresses(profile):
    saved = backup.create_app_backup("one", 1)
    assert "scgi://" not in str(backup.preview_backup(saved["id"], 1))


def test_trackers_of_removed_torrents_are_forgotten(profile):
    tracker_cache._store_many(1, {"A": [{"url": "http://a.example.org", "domain": "a.example.org"}], "B": [{"url": "http://b.example.org", "domain": "b.example.org"}]})
    assert tracker_cache.forget_removed(1, ["A"]) == 1
    assert tracker_cache.cached_domains_for_profile(1) == ["a.example.org"]


@pytest.mark.parametrize("data", [b"l" * 50000, b"d4:info-5:abcde", b"d4:infoi1"])
def test_broken_torrent_files_give_a_clear_error(data):
    with pytest.raises(torrent_meta.BencodeError):
        torrent_meta.parse_torrent(data)


def test_created_torrent_is_read_back(tmp_path):
    folder = tmp_path / "Folder"
    folder.mkdir()
    (folder / "a.bin").write_bytes(b"x" * 300000)
    (folder / b"\xff.bin".decode("utf-8", "surrogateescape")).write_bytes(b"y")
    created = torrent_creator.build_torrent(str(folder), trackers="http://t.example.org/announce")
    parsed = torrent_meta.parse_torrent(created["data"])
    assert parsed["info_hash"].upper() == created["info_hash"] and created["file_count"] == 2


def test_file_that_grows_while_it_is_hashed_is_refused(tmp_path):
    path = tmp_path / "a.bin"
    path.write_bytes(b"x" * 100)
    with pytest.raises(ValueError, match="changed"):
        torrent_creator._piece_hashes([(path, ["a.bin"], 50)], 16384)


def test_download_that_drips_is_ended(monkeypatch):
    server = socket.create_server(("127.0.0.1", 0))

    def drip():
        peer, _address = server.accept()
        peer.recv(4096)
        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        try:
            for _ in range(200):
                peer.sendall(b"x")
                time.sleep(0.02)
        except OSError:
            pass

    threading.Thread(target=drip, daemon=True).start()
    monkeypatch.setattr(safe_http, "_allowed_ip", lambda value, allow_private=False: True)
    start = time.monotonic()
    monkeypatch.setattr(safe_http, "MIN_TOTAL_SECONDS", 0.3)
    with pytest.raises(TimeoutError):
        safe_http.fetch_public(f"http://127.0.0.1:{server.getsockname()[1]}/", timeout=0.1)
    assert time.monotonic() - start < 3
