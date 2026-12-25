"""Job scheduler rules and failure handling. No rTorrent is needed."""
import json
import time

import pytest

from pytorrent import db
from pytorrent.services import rtorrent, workers

LIMITS = {1: {"heavy": 5, "light": 4, "ordered": 1, "urgent": 4}, 2: {"heavy": 5, "light": 4, "ordered": 1, "urgent": 4}}


def row(job_id, action, hashes=(), profile=1, **payload):
    return {"id": job_id, "action": action, "profile_id": profile, "payload_json": json.dumps({"hashes": list(hashes), **payload})}


def chosen(rows, runners=(), limits=LIMITS, retry_at=None):
    return [item["id"] for item, _runner in workers._startable_jobs(rows, list(runners), limits, retry_at or {}, 100.0)]


def test_waiting_ordered_jobs_do_not_block_others():
    rows = [row(f"m{i}", "move", [f"A{i}"]) for i in range(50)] + [row("s", "start", ["B"]), row("other", "move", ["C"], profile=2)]
    assert chosen(rows) == ["m0", "s", "other"]


def test_jobs_for_one_torrent_keep_their_order():
    rows = [row("a", "stop", ["A"]), row("b", "start", ["a"]), row("c", "start", ["B"])]
    assert chosen(rows) == ["a", "c"]


def test_forced_job_overtakes_waiting_but_not_running():
    rows = [row("m1", "move", ["A"]), row("m2", "move", ["B"]), row("f", "move", ["B"], force_job=True)]
    running = [workers._Runner("m1", "heavy", {1}, True, {"A"})]
    assert chosen(rows, running) == ["f"]
    busy = [workers._Runner("x", "heavy", {1}, False, {"B"})]
    assert "f" not in chosen(rows, busy)


def test_transfer_uses_the_slot_of_both_profiles():
    rows = [row("t", "profile_transfer", ["A"], target_profile_id=2), row("m", "move", ["B"], profile=2)]
    assert chosen(rows) == ["t"]


def test_lane_limit_and_retry_delay():
    rows = [row(f"s{i}", "start", [f"A{i}"]) for i in range(6)]
    assert chosen(rows, retry_at={"s0": 150.0}) == ["s1", "s2", "s3", "s4"]


@pytest.fixture
def queue(monkeypatch):
    db.init_db()
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
        conn.execute("DELETE FROM jobs")
    monkeypatch.setattr(workers, "_emit_torrent_refresh", lambda *args: None)
    yield
    with db.connect() as conn:
        conn.execute("DELETE FROM jobs")


def run(job_id):
    workers._retry_at.clear()
    workers._start_ready_jobs()
    for _ in range(200):
        if job_id not in workers._runners:
            break
        time.sleep(0.02)
    return workers._job_row(job_id)


def test_outage_does_not_use_up_attempts(queue, monkeypatch):
    results = [rtorrent.RtorrentUnavailableError("down")] * 4 + [{"ok": True, "count": 1}]

    def execute(*args, **kwargs):
        item = results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(workers, "_execute", execute)
    job_id = workers.enqueue("start", 1, {"hashes": ["A"]}, user_id=1, system_managed=True)
    for attempt in range(4):
        job = run(job_id)
        assert job["status"] == "pending" and job["attempts"] == 0
        assert workers._retry_at[job_id] > time.monotonic() + workers.UNAVAILABLE_RETRY_DELAYS[attempt] - 3
    assert run(job_id)["status"] == "done"


def test_failed_result_fails_the_job(queue, monkeypatch):
    monkeypatch.setattr(workers, "_execute", lambda *a, **k: {"ok": False, "error": "disk full", "results": []})
    job = run(workers.enqueue("start", 1, {"hashes": ["A"]}, user_id=1, system_managed=True))
    assert job["status"] == "failed" and "disk full" in job["error"] and json.loads(job["result_json"])["ok"] is False


def test_watchdog_ends_only_jobs_without_progress(queue, monkeypatch):
    release = []

    def execute(*args, **kwargs):
        while not release:
            time.sleep(0.02)
        return {"ok": True}

    monkeypatch.setattr(workers, "_execute", execute)
    job_id = workers.enqueue("move", 1, {"hashes": ["A"]}, user_id=1, system_managed=True)
    workers._start_ready_jobs()
    time.sleep(0.2)
    workers._timeout_running_jobs()
    assert workers._job_row(job_id)["status"] == "running"
    runner = workers._runners[job_id]
    runner.beat_at -= 100000
    workers._timeout_running_jobs()
    assert workers._job_row(job_id)["status"] == "failed"
    release.append(1)
    time.sleep(0.2)
    assert workers._job_row(job_id)["status"] == "failed"


def test_interrupted_job_is_continued(queue, monkeypatch):
    seen = {}
    monkeypatch.setattr(workers, "_execute", lambda profile, action, payload, **k: seen.update(payload) or {"ok": True})
    job_id = workers.enqueue("move", 1, {"hashes": ["A", "B"]}, user_id=1, system_managed=True)
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status='running', heartbeat_at='2020-01-01T00:00:00+00:00', state_json=? WHERE id=?", (json.dumps({"completed_hashes": ["A"]}), job_id))
    workers._take_over_orphans()
    assert run(job_id)["status"] == "done"
    assert seen["__resume_state"] == {"completed_hashes": ["A"]}


def test_retry_runs_only_what_failed(queue, monkeypatch):
    seen = []

    def execute(profile, action, payload, **kwargs):
        state = payload["__resume_state"]
        seen.append(state)
        hashes = [h for h in payload["hashes"] if h not in (state.get("completed_hashes") or [])]
        results = [*(state.get("results") or []), *({"hash": h, "error": "disk is full"} if len(seen) == 1 and h != "A" else {"hash": h, "ok": True} for h in hashes)]
        workers._checkpoint_job(payload["__job_id"], {"completed_hashes": payload["hashes"], "results": results, "pre_states": {"B": 1}})
        return {"ok": len(seen) > 1, "error": "disk is full", "results": results}

    monkeypatch.setattr(workers, "_execute", execute)
    monkeypatch.setattr(workers, "_authorize_manual_job_control", lambda *args: None)
    job_id = workers.enqueue("move", 1, {"hashes": ["A", "B", "C"], "path": "/x"}, user_id=1)
    assert run(job_id)["status"] == "failed"
    assert workers.retry_job(job_id, 1)
    assert run(job_id)["status"] == "done"
    assert seen[1] == {"completed_hashes": ["A"], "results": [{"hash": "A", "ok": True}], "pre_states": {"B": 1}}


def test_list_is_read_once_for_jobs_that_end_together(monkeypatch):
    import threading

    class Socket:
        sleep = staticmethod(time.sleep)

        def start_background_task(self, target, *args):
            threading.Thread(target=target, args=args, daemon=True).start()

    reads = []
    monkeypatch.setattr(workers, "_socketio", Socket())
    monkeypatch.setattr(workers, "_emit_torrent_refresh", lambda profile, action: reads.append(time.sleep(0.05)))
    monkeypatch.setattr(workers, "_STATE_REFRESH_DELAYS", (0.1, 0.3))
    for _ in range(50):
        workers._request_torrent_refresh({"id": 7}, "stop")
    for _ in range(200):
        if 7 not in workers._refresh_running:
            break
        time.sleep(0.02)
    assert 7 not in workers._refresh_running and 2 <= len(reads) <= 4
