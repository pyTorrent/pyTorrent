"""What the panel says while rTorrent does not answer."""
import os
import time

import pytest

from pytorrent import db
from pytorrent.services import rtorrent, rtorrent_activity as activity

PROFILE = {"id": 960, "scgi_url": "scgi://127.0.0.1:9", "is_remote": 0}


@pytest.fixture
def process(monkeypatch, tmp_path):
    """A local rTorrent process that can be put into any state."""
    state = {"pid": 77, "state": "S", "cpu": 0.0, "started": time.time() - 9000}
    facts = {"url": PROFILE["scgi_url"], "pid": 77, "session": str(tmp_path), "start_seconds": 400}
    monkeypatch.setattr(activity, "_load_facts", lambda profile_id, url: facts)
    monkeypatch.setattr(activity, "_find_process", lambda facts: state["pid"])
    monkeypatch.setattr(activity, "_process_load", lambda pid, outage: (state["state"], state["cpu"]))
    monkeypatch.setattr(activity, "_process_started", lambda pid: state["started"])
    for index in range(100):
        for name in (f"{index:040X}.torrent", f"{index:040X}.torrent.rtorrent"):
            (tmp_path / name).write_text("x")
            os.utime(tmp_path / name, (1, 1))
    os.utime(tmp_path, (1, 1))
    state.update(facts=facts, path=tmp_path)
    return state


def phase(silent=30, **health):
    outage = {"since": time.time() - silent, "url": PROFILE["scgi_url"], "phases": {}}
    return activity._phase(PROFILE, {"consecutive_failures": 1, "last_error": "timed out", **health}, outage)


def test_start_shows_an_estimate_from_the_last_start(process):
    process["pid"], process["started"] = 78, time.time() - 100
    assert phase(last_error="Connection refused")["phase"] == "starting"
    result = phase()
    assert result["phase"] == "starting" and "100 torrents" in result["detail"]
    assert result["progress"]["percent"] == 25 and 290 <= result["progress"]["seconds_left"] <= 310


def test_session_save_shows_how_much_is_written(process):
    for index in range(40):
        os.utime(process["path"] / f"{index:040X}.torrent.rtorrent")
    result = phase()
    assert result["phase"] == "saving_session"
    assert result["progress"]["done"] == 40 and result["progress"]["total"] == 100


@pytest.mark.parametrize("state, cpu, silent, expected", [
    ("T", 0.0, 30, "suspended"), ("Z", 0.0, 30, "not_running"), ("D", 0.0, 30, "disk"),
    ("R", 0.9, 30, "cpu"), ("S", 0.0, 30, "slow"), ("S", 0.0, 900, "hung"),
])
def test_process_states(process, state, cpu, silent, expected):
    process.update(state=state, cpu=cpu)
    assert phase(silent)["phase"] == expected


def test_stopped_and_remote_rtorrent(process):
    process["pid"] = 0
    assert phase(last_error="[Errno 111] Connection refused")["phase"] == "not_running"
    assert phase()["phase"] == "silent"
    process["facts"]["visible"] = True
    assert phase()["phase"] == "not_running"
    assert activity._phase({**PROFILE, "scgi_url": "scgi://192.0.2.1:9"}, {"consecutive_failures": 1, "last_error": "Connection refused"}, {"since": time.time()})["phase"] == "refused"


def test_outage_begins_and_ends(process, monkeypatch):
    db.init_db()
    health = {"consecutive_failures": 0, "silent_seconds": 1.0, "last_success_at": time.time()}
    logged, facts = [], []
    monkeypatch.setattr(activity.rtorrent, "endpoint_health", lambda url: health)
    monkeypatch.setattr(activity.operation_logs, "record", lambda *args, **kwargs: logged.append(args[2]))
    monkeypatch.setattr(activity, "_schedule_facts", lambda profile, outage=None: facts.append(outage))
    assert activity.check(PROFILE) is None
    health.update(silent_seconds=100.0)
    state = activity.check(PROFILE)
    assert state["answering"] is False and 99 <= state["silent_seconds"] <= 101
    assert activity.current(960)["phase"] == state["phase"]
    health.update(silent_seconds=0.0, last_success_at=time.time())
    assert activity.check(PROFILE)["answering"] is True
    assert activity.current(960) == {"profile_id": 960, "answering": True}
    assert len(logged) == 1 and "1 min 40 s" in logged[0] and facts[-1]["until"]


def test_a_call_without_an_answer_is_noticed_before_it_times_out():
    state = rtorrent.EndpointState(2)
    state.acquire(1)
    state.silent_since -= 10
    assert state.snapshot()["silent_seconds"] >= 10
    state.release(probe=False, error=TimeoutError("timed out"), elapsed=10)
    assert state.snapshot()["silent_seconds"] == 0 and state.snapshot()["failing_since"] <= time.time() - 10
    state.acquire(1)
    state.release(probe=False, error=None, elapsed=0.1)
    assert state.snapshot()["failing_since"] == 0


@pytest.mark.parametrize("answered_before, expected", [(-500, 90), (-5, 400)])
def test_duration_of_a_start_is_remembered(process, monkeypatch, answered_before, expected):
    """The outage of a new process was its start; later outages of the same process were not."""
    db.init_db()
    now = time.time()
    process["started"] = now - 90
    monkeypatch.setattr(activity, "_is_rtorrent", lambda pid: True)
    monkeypatch.setattr(activity.rtorrent, "client_for", lambda profile: type("C", (), {"call": lambda self, name: 78 if name == "system.pid" else "/s"})())
    activity._remember(PROFILE, {"since": now - 85, "until": now, "answered_before": now + answered_before})
    assert activity._facts[960]["start_seconds"] == expected
