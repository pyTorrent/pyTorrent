"""Backups, tracker cache, filter counts, saved start settings and the orphan script."""
import json
import sys
from pathlib import Path

import pytest

from pytorrent import db
from pytorrent.services import backup, preferences, rtorrent, startup_config, torrent_summary, tracker_cache
from pytorrent.services.rtorrent.state import classify

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rtorrent_orphan_cleanup as orphans  # noqa: E402


@pytest.fixture
def profile():
    db.init_db()
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
        for table in ("tracker_summary_cache", "rtorrent_config_overrides", "app_backups", "jobs"):
            conn.execute(f"DELETE FROM {table}")
    return {"id": 1, "user_id": 1, "scgi_url": "scgi://127.0.0.1:1", "name": "test"}


def test_app_backup_is_restored_and_has_a_way_back(profile):
    saved = backup.create_app_backup("before", 1)
    with db.connect() as conn:
        conn.execute("UPDATE rtorrent_profiles SET name='changed' WHERE id=1")
    result = backup.restore_app_backup(saved["id"], 1)
    assert preferences.get_profile(1, 1)["name"] == "test"
    backup.restore_app_backup(result["safety_backup_id"], 1)
    assert preferences.get_profile(1, 1)["name"] == "changed"


def test_backup_hides_the_address_from_ordinary_users(profile, monkeypatch):
    saved = backup.create_profile_backup("one", 1, 1)
    monkeypatch.setattr(backup, "_is_admin_user", lambda user_id=None: False)
    monkeypatch.setattr(backup, "_backup_row_visible", lambda row, user_id: True)
    payload = backup.payload_for_backup(saved["id"], 1)
    assert "scgi://" not in json.dumps(payload)


def test_retention_keeps_manual_backups(profile):
    manual, automatic = backup.create_app_backup("mine", 1), backup.create_app_backup("auto", 1, automatic=True)
    with db.connect() as conn:
        conn.execute("UPDATE app_backups SET created_at='2020-01-01T00:00:00+00:00'")
    assert backup.prune_old_backups(1, 30, "app") == 1
    ids = {row["id"] for row in backup.list_backups(1, "app")}
    assert manual["id"] in ids and automatic["id"] not in ids


def test_trackers_are_read_in_batches(profile):
    hashes = [f"{number:040d}" for number in range(450)]
    batches = []

    def loader(batch):
        batches.append(len(batch))
        # The last torrent was removed in the meantime.
        return {h: [{"url": "https://t.example.org/announce"}, {"url": "udp://t.example.org:1"}] for h in batch if h != hashes[-1]}

    for _ in range(3):
        summary = tracker_cache.summary(profile, hashes, loader, scan_limit=200)
    assert batches == [200, 200, 50]
    assert summary["trackers"][0]["domain"] == "t.example.org" and summary["trackers"][0]["count"] == 449
    assert summary["pending"] == 1 and len(summary["errors"]) == 1


@pytest.mark.parametrize("flags, group", [
    (dict(state=1, active=1, hashing=0, complete=0), "downloading"),
    (dict(state=1, active=1, hashing=0, complete=1), "seeding"),
    (dict(state=1, active=0, hashing=0, complete=1), "paused"),
    (dict(state=1, active=0, hashing=1, complete=0), "checking"),
    (dict(state=0, active=0, hashing=0, complete=0), "stopped"),
    (dict(state=0, active=0, hashing=0, complete=0, label="Smart Queue Stopped"), "queued"),
    (dict(state=0, active=0, hashing=0, complete=0, missing_marker=True), "missing_data"),
    (dict(state=0, active=0, hashing=0, complete=0, label="Smart Queue Stopped", missing_marker=True), "missing_data"),
    (dict(state=0, active=0, hashing=0, complete=1, missing_marker=True), "stopped"),
    (dict(state=1, active=0, hashing=1, complete=0, check_failed=True), None),
])
def test_every_torrent_is_in_one_status_group(flags, group):
    row = {**flags, **classify(**flags), "hash": "A" * 40}
    counts = {name: bucket["count"] for name, bucket in torrent_summary.build_summary([row])["filters"].items()}
    assert counts.pop("all") == 1
    error = counts.pop("error")
    if flags.get("check_failed"):
        assert error == (1 if row["status"] == "Error" else 0)
    elif group == "queued":
        assert counts["queued"] + counts["stopped"] == 1
    else:
        assert [name for name, count in counts.items() if count] == [group]


def test_saved_settings_are_applied_after_every_start_of_rtorrent(profile, monkeypatch):
    with db.connect() as conn:
        conn.execute("INSERT INTO rtorrent_config_overrides(profile_id,key,value,baseline_value,apply_on_start,updated_at) VALUES(1,'trackers.numwant','50','80',1,?)", (db.utcnow(),))
    process, applied = {"pid": 10}, []

    class Client:
        def call(self, method):
            if not process["pid"]:
                raise rtorrent.RtorrentUnavailableError("refused")
            return process["pid"]

    class Socket:
        def emit(self, *args, **kwargs):
            pass

    monkeypatch.setattr(rtorrent, "client_for", lambda _profile: Client())
    monkeypatch.setattr(rtorrent, "apply_startup_overrides", lambda _profile: applied.append(process["pid"]) or {"ok": True})
    startup_config._applied_processes.clear()
    for pid in (10, 10, 0, 11, 11):
        process["pid"] = pid
        startup_config._apply_profile(Socket(), profile)
    assert applied == [10, 11]


@pytest.fixture
def orphan_run(profile, tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    for name in ("used", "orphan", "new"):
        (data / name).mkdir(parents=True)
        (data / name / "file").write_text("x")
    lists = []
    monkeypatch.setattr(orphans, "read_expected_mount_points", lambda root: set())
    monkeypatch.setattr(orphans, "read_mount_info", lambda root: [])

    def run(first, second, *options):
        lists[:] = [first, second]
        monkeypatch.setattr(orphans, "query_profile_payloads", lambda _profile: (
            [{"hash": name, "path": str(data / name)} for name in (lists.pop(0) if len(lists) > 1 else lists[0])], [], str(data), ""))
        monkeypatch.setattr(sys, "argv", ["x", str(data), "--db", str(db.DB_PATH), "--profile", "1", *options])
        return orphans.main(), sorted(path.name for path in data.iterdir())

    return run


def test_orphans_are_deleted_except_data_added_meanwhile(orphan_run):
    assert orphan_run(["used"], ["used", "new"], "--delete") == (0, ["new", "used"])


def test_orphan_deletion_is_refused_when_the_list_is_suspicious(orphan_run):
    everything = ["new", "orphan", "used"]
    assert orphan_run([], [], "--delete") == (3, everything)
    assert orphan_run(["used", "new", "orphan"][:2], [], "--delete") == (3, everything)
    with db.connect() as conn:
        conn.execute("INSERT INTO jobs(id,user_id,profile_id,action,status,payload_json,created_at,updated_at) VALUES('j',1,1,'move','running','{}',?,?)", (db.utcnow(), db.utcnow()))
    assert orphan_run(["used"], ["used"], "--delete") == (3, everything)


def test_bulk_job_is_logged_in_one_transaction(monkeypatch):
    """1000 torrents mean one commit and small rows, with the result of each torrent in its own row."""
    from pytorrent.services import operation_logs

    hashes = [f"{i:040X}" for i in range(1000)]
    result = {"ok": True, "results": [{"hash": h, "ok": True} for h in hashes[1:]], "errors": [{"hash": hashes[0], "error": "refused"}]}
    sent, opened = [], []
    monkeypatch.setattr(operation_logs, "_emit_created_log", lambda profile_id, row: sent.append(row))
    monkeypatch.setattr(operation_logs, "_socketio", object())
    real = operation_logs.connect
    monkeypatch.setattr(operation_logs, "connect", lambda: opened.append(1) or real())
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(951,1,'log','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
    operation_logs.record_job_event(951, "start", "done", {"hashes": hashes}, result, job_id="bulk-log", user_id=1)
    assert len(opened) < 10 and len(sent) == operation_logs.MAX_LIVE_ROWS
    with db.connect() as conn:
        rows = conn.execute("SELECT torrent_hash, details_json FROM operation_logs WHERE profile_id=951 ORDER BY id").fetchall()
    assert [row["torrent_hash"] for row in rows] == hashes
    assert max(len(row["details_json"]) for row in rows) < 2000
    assert "refused" in rows[0]["details_json"] and "refused" not in rows[1]["details_json"]


def test_waiting_jobs_start_as_soon_as_rtorrent_answers(monkeypatch):
    from pytorrent.services import workers

    now = 1000.0
    health = {"consecutive_failures": 2, "last_success_at": now - 50}
    monkeypatch.setattr(workers.rtorrent, "endpoint_health", lambda url: health)
    monkeypatch.setattr(workers, "_waiting_for_rtorrent", {"job": ("scgi://127.0.0.1:1", now)})
    monkeypatch.setattr(workers, "_retry_at", {"job": 9e9})
    workers._release_waiting_jobs()
    assert "job" in workers._retry_at
    health.update(consecutive_failures=0, last_success_at=now + 60)
    workers._release_waiting_jobs()
    assert not workers._retry_at and not workers._waiting_for_rtorrent


def test_steps_of_a_bulk_job_are_one_log_row():
    from pytorrent.services import operation_logs

    with db.connect() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM operation_logs").fetchone()["n"]
    operation_logs.record_job_event(951, "stop", "retry", {"hashes": ["A" * 40, "B" * 40]}, job_id="steps", user_id=1)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM operation_logs").fetchone()["n"] == before + 1
