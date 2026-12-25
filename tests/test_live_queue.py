"""Smart Queue and Download Planner against a real rTorrent, see live.py."""
import pytest

from live import targets, wait_for
from test_live_states import rt  # noqa: F401  (fixture)
from pytorrent import db
from pytorrent.config import SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL
from pytorrent.services import download_planner as planner, profile_speed_limits, smart_queue as sq
from pytorrent.services.torrent_cache import torrent_cache

pytestmark = pytest.mark.skipif(not targets(), reason="PYTORRENT_TEST_SCGI is not set")


@pytest.fixture(autouse=True)
def clean(rt):  # noqa: F811
    db.init_db()
    with db.connect() as conn:
        for table in ("smart_queue_settings", "smart_queue_holds", "smart_queue_stalled", "smart_queue_start_grace",
                      "smart_queue_history", "download_plan_settings", "download_plan_paused", "profile_speed_limits", "app_settings"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT OR IGNORE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
    torrent_cache.clear_profile(1)
    planner.reset_runtime_state(1)


def running(rt, hashes):  # noqa: F811
    return {h for h in hashes if rt.state(h)["running"]}


def test_queue_limits_and_rotates(rt):  # noqa: F811
    hashes = [rt.add(f"t{i}", complete=False) for i in range(4)]
    sq.save_settings(1, {"enabled": True, "max_active_downloads": 2, "stalled_seconds": 30, "start_grace_seconds": 0, "min_seeds": 0})
    result = sq.check(rt.profile)
    assert result["ok"] and len(result["stopped"]) == 2, result
    active = running(rt, hashes)
    assert len(active) == 2
    assert all(rt.row(h)["status"] == "Queued" and rt.row(h)["label"] == SMART_QUEUE_LABEL for h in set(hashes) - active)
    # The two running ones have no sources: after the timer they give way to the waiting ones.
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM smart_queue_stalled").fetchone()["n"] == 2
        conn.execute("UPDATE smart_queue_stalled SET first_stalled_at='2020-01-01T00:00:00+00:00'")
    result = sq.check(rt.profile, force=True)
    assert result["stalled_stopped"] == 2 and len(result["started"]) == 2, result
    assert running(rt, hashes) == set(hashes) - active
    assert all(rt.row(h)["label"] == SMART_QUEUE_STALLED_LABEL for h in active)
    assert all(rt.row(h)["label"] == "" for h in set(hashes) - active)
    # Nobody else waits, so stalled ones come back when their time has come.
    sq.save_settings(1, {"max_active_downloads": 3})
    assert sq.check(rt.profile, force=True)["started"] == []
    with db.connect() as conn:
        conn.execute("UPDATE smart_queue_holds SET retry_at=1")
    assert len(sq.check(rt.profile, force=True)["retried"]) == 1
    assert len(running(rt, hashes)) == 3
    dry = sq.dry_run(rt.profile)
    assert dry["ok"] and dry["summary"]["active_before"] == 3


def test_status_explains_the_queue_and_start_next(rt):  # noqa: F811
    run, plain, wanted, dead = (rt.add(n, start=n == "run", complete=False) for n in ("run", "plain", "wanted", "dead"))
    rt.client.call("d.priority.set", plain, 3)
    rt.client.call("d.custom1.set", dead, SMART_QUEUE_STALLED_LABEL)
    sq.save_settings(1, {"enabled": True, "max_active_downloads": 1})
    torrent_cache.refresh(rt.profile)
    status = sq.queue_status(1)
    assert [t["hash"] for t in status["running"]] == [run] and [t["hash"] for t in status["next"]] == [plain, wanted]
    assert [t["hash"] for t in status["stalled"]] == [dead] and status["counts"]["next"] == 2
    assert sq.start_next(1, [dead, wanted, run, "F" * 40]) == {"changed": [dead, wanted], "skipped": [run, "F" * 40]}
    status = sq.queue_status(1)
    assert [(t["hash"], t["asked"]) for t in status["next"]] == [(dead, True), (wanted, True), (plain, False)]
    sq.start_next(1, [wanted], False)
    assert [t["hash"] for t in sq.queue_status(1)["next"]] == [dead, plain, wanted]
    sq.save_settings(1, {"max_active_downloads": 2})
    assert sq.check(rt.profile, force=True)["started"] == [dead]
    torrent_cache.refresh(rt.profile)
    status = sq.queue_status(1)
    assert {t["hash"] for t in status["running"]} == {run, dead} and [t["hash"] for t in status["next"]] == [plain, wanted]
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM smart_queue_holds WHERE torrent_hash=?", (dead,)).fetchone()


def test_queue_uses_live_state_not_the_snapshot(rt):  # noqa: F811
    paused, checking = rt.add("p", complete=False), rt.add("c", start=False, complete=False)
    snapshot = [dict(rt.row(paused)), dict(rt.row(checking))]
    rt.do("pause", paused)
    sq.save_settings(1, {"enabled": True, "max_active_downloads": 1})
    snapshot[0].update(state=0, paused=False, status="Stopped")
    result = sq.check(rt.profile, torrents_snapshot=snapshot)
    assert result["ok"] and rt.row(paused)["status"] == "Paused"


def test_start_failure_goes_to_the_back(rt):  # noqa: F811
    bad, good = rt.add("bad", start=False, complete=False), rt.add("good", start=False, complete=False)
    (rt.dir / "file").write_text("a file, so nothing can be saved below it")
    rt.client.call("d.directory.set", bad, str(rt.dir / "file"))
    rt.client.call("d.priority.set", bad, 3)
    sq.save_settings(1, {"enabled": True, "max_active_downloads": 1})
    started = []
    for _ in range(3):
        started += sq.check(rt.profile, force=True)["started"]
    assert good in started and rt.state(good)["running"]
    assert rt.row(bad)["status"] == "Error" and rt.row(bad)["message"]


def test_check_that_cannot_open_the_data(rt):  # noqa: F811
    """The state after a disk was not mounted: every action has to work again."""
    h = rt.add("lost", start=False, complete=False)
    (rt.dir / "file").write_text("x")
    for action, status in (("stop", "Stopped"), ("start", "Downloading")):
        rt.client.call("d.directory.set", h, str(rt.dir / "file"))
        rt.do("start", h)
        assert wait_for(lambda: rt.row(h)["status"] == "Error")
        if action == "start":
            rt.client.call("d.stop", h)
            rt.client.call("d.directory.set", h, str(rt.dir))
        assert rt.do(action, h)["ok"]
        assert wait_for(lambda: rt.row(h)["status"] == status)
    rt.do("stop", h)


def test_planner_pause_blocks_queue_and_restores(rt):  # noqa: F811
    mine, theirs, waiting = rt.add("a", complete=False), rt.add("b", complete=False), rt.add("w", start=False, complete=False)
    rt.do("pause", theirs)
    profile_speed_limits.save_limits(1, 204800, 0)
    rt.client.call("throttle.global_down.max_rate.set", "", 204800)
    sq.save_settings(1, {"enabled": True, "max_active_downloads": 5})
    plan = {"enabled": True, "quiet_hours_enabled": True, "quiet_start": "00:00", "quiet_end": "00:00", "weekday_up": 51200, "weekend_up": 51200}
    planner.save_settings(1, plan, 1)
    result = planner.enforce(rt.profile, force=True, system_execution=True)
    assert result["paused"] == 1, (rt.state(theirs), rt.state(waiting))
    assert rt.row(mine)["status"] == "Paused"
    assert rt.client.multicall([("throttle.global_down.max_rate",), ("throttle.global_up.max_rate",)]) == [204800, 51200]
    assert sq.check(rt.profile, force=True)["planner_paused"]
    assert not rt.state(waiting)["state"]
    planner.save_settings(1, {**plan, "enabled": False}, 1)
    planner.enforce(rt.profile, system_execution=True, force=True)
    assert rt.row(mine)["status"] == "Downloading"
    assert rt.row(theirs)["status"] == "Paused"
    assert rt.client.multicall([("throttle.global_down.max_rate",), ("throttle.global_up.max_rate",)]) == [204800, 0]
    assert sq.check(rt.profile, force=True)["started"] == [waiting]
    rt.client.call("throttle.global_down.max_rate.set", "", 0)


def test_live_refresh_reports_state_changes(rt):  # noqa: F811
    h = rt.add()
    assert torrent_cache.refresh(rt.profile)["ok"]
    before = torrent_cache.snapshot(1)
    rt.do("pause", h)
    live = torrent_cache.refresh_live(rt.profile)
    assert any(row["hash"] == h and row["status"] == "Paused" for row in live["updated"])
    assert next(row for row in before if row["hash"] == h)["status"] == "Seeding"
