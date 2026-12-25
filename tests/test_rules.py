"""Automation, ratio and RSS rules. No rTorrent is needed."""
import json

import pytest

from pytorrent import db
from pytorrent.services import automation_rules, ratio_rules, rss, rtorrent, workers
from pytorrent.services.torrent_cache import torrent_cache

PROFILE = {"id": 1, "user_id": 1, "name": "test"}


def torrent(h="A" * 40, **changes):
    return {"hash": h, "name": "t", "status": "Seeding", "state": 1, "paused": False, "hashing": 0, "complete": 1, "progress": 100.0,
            "ratio": 3.0, "seeds": 0, "label": "", "path": "/data/", "completed_at": 1, "up_rate": 0, "ratio_group": "", **changes}


@pytest.fixture
def rows(monkeypatch):
    db.init_db()
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test','scgi://127.0.0.1:1',?,?)", (db.utcnow(), db.utcnow()))
        for table in ("jobs", "automation_rules", "automation_rule_state", "automation_history", "ratio_groups", "ratio_assignments"):
            conn.execute(f"DELETE FROM {table}")
    automation_rules._failures.clear()
    current = []
    monkeypatch.setattr(torrent_cache, "current", lambda profile, max_age_seconds=20.0: list(current))
    monkeypatch.setattr(rtorrent, "list_torrents", lambda profile: list(current))
    monkeypatch.setattr(workers, "_start_ready_jobs", lambda: 0)
    return current


def rule(conditions, effects, cooldown=0):
    return automation_rules.save_rule(1, {"name": "r", "conditions": conditions, "effects": effects, "cooldown_minutes": cooldown}, 1)


def passed():
    return automation_rules.check(PROFILE, user_id=1, system_execution=True)["applied"]


def finish(status="done"):
    with db.connect() as conn:
        jobs = conn.execute("SELECT * FROM jobs WHERE status='pending'").fetchall()
        conn.execute("UPDATE jobs SET status=? WHERE status='pending'", (status,))
    for job in jobs:
        payload = json.loads(job["payload_json"])
        (automation_rules.record_job_success if status == "done" else automation_rules.record_job_failure)(job, payload)
        ratio_rules.record_job_result(job["id"], job, payload, status == "done")
    return [(job["action"], json.loads(job["payload_json"])) for job in jobs]


def test_rule_does_not_repeat_what_is_already_done(rows):
    rule([{"type": "completed"}], [{"type": "stop"}])
    rows[:] = [torrent(), torrent("B" * 40, state=0, status="Stopped")]
    assert [item["hash"] if "hash" in item else item for item in passed()] and [p["hashes"] for _a, p in finish()] == [["A" * 40]]
    rows[0].update(state=0, status="Stopped")
    assert passed() == [] and finish() == []


def test_recheck_runs_once_while_the_rule_matches(rows):
    rule([{"type": "completed"}], [{"type": "recheck"}])
    rows[:] = [torrent()]
    assert passed() and finish()
    rows[0].update(hashing=1, complete=0, progress=0.0, status="Checking")
    assert not passed()
    rows[0].update(hashing=0, complete=1, progress=100.0, status="Seeding")
    assert not passed()
    rows[0].update(complete=0, status="Downloading")
    assert not passed()
    rows[0].update(complete=1, status="Seeding")
    assert passed()


def test_stopped_or_checked_torrent_is_not_treated_as_without_seeds(rows):
    rule([{"type": "no_seeds", "seeds": 0}], [{"type": "remove", "remove_data": True}])
    rows[:] = [torrent(state=0, status="Queued", complete=0), torrent("B" * 40, status="Checking", hashing=1)]
    assert not passed()
    rows[:] = [torrent(status="Downloading", complete=0)]
    assert passed()


def test_failed_rule_waits_before_the_next_attempt(rows, monkeypatch):
    rule([{"type": "completed"}], [{"type": "stop"}])
    rows[:] = [torrent()]
    assert passed()
    finish("failed")
    assert not passed()
    now = automation_rules._now_ts()
    monkeypatch.setattr(automation_rules, "_now_ts", lambda: now + 61)
    assert passed()


@pytest.mark.parametrize("condition", [{"type": "path_contains", "text": " "}, {"type": "label_has"}, {"type": "ratio_gte", "ratio": "x"}, {"type": "nonsense"}])
def test_incomplete_conditions_are_rejected(rows, condition):
    with pytest.raises(ValueError):
        rule([condition], [{"type": "stop"}])


def test_set_labels_keeps_the_hold_of_the_queue(rows):
    label = automation_rules.SMART_QUEUE_LABEL
    rule([{"type": "completed", "negate": True}], [{"type": "set_labels", "labels": "Movies"}])
    rows[:] = [torrent(complete=0, status="Queued", label=label)]
    assert passed()
    action, payload = finish()[0]
    assert action == "edit_labels" and payload["replace"] == ["Movies"] and label in payload["keep"]
    rows[0]["label"] = f"Movies, {label}"
    assert passed() == []


def test_label_effects_share_one_job(rows):
    rule([{"type": "completed"}], [{"type": "add_label", "label": "Done"}])
    rows[:] = [torrent(label="A"), torrent("B" * 40, label="B"), torrent("C" * 40, label="Done")]
    assert passed()
    assert [(action, payload["add"], payload["hashes"]) for action, payload in finish()] == [("edit_labels", ["Done"], ["A" * 40, "B" * 40])]


def test_timed_condition_counts_from_its_start(rows, monkeypatch):
    rule([{"type": "no_seeds", "seeds": 0, "minutes": 10}], [{"type": "stop"}])
    rows[:] = [torrent(status="Downloading", complete=0), torrent("B" * 40, status="Downloading", complete=0, seeds=5)]
    assert passed() == []
    with db.connect() as conn:
        # Only the torrent that meets the condition is stored.
        assert [row["torrent_hash"] for row in conn.execute("SELECT torrent_hash FROM automation_rule_state").fetchall()] == ["A" * 40]
    now = automation_rules._now_ts()
    monkeypatch.setattr(automation_rules, "_now_ts", lambda: now + 601)
    rows[0]["seeds"] = 3
    assert passed() == []
    rows[0]["seeds"] = 0
    # The time starts again after the interruption; utcnow is still the real one, so the condition is old enough.
    assert [item["hash"] for item in passed()] == ["A" * 40]


def ratio_group(**changes):
    values = {"action": "stop", "ignore_private": 0, "min_ratio": 1, "max_ratio": 2, **changes}
    with db.connect() as conn:
        conn.execute("INSERT INTO ratio_groups(profile_id,name,min_ratio,max_ratio,ignore_private,action,enabled,created_at,updated_at) VALUES(1,'g',?,?,?,?,1,'2020','2020')",
                     (values["min_ratio"], values["max_ratio"], values["ignore_private"], values["action"]))


def ratio():
    return ratio_rules.check(PROFILE, user_id=1, system_execution=True)["applied"]


def test_ratio_rule_applies_again_after_the_torrent_was_added_again(rows):
    ratio_group()
    rows[:] = [torrent(ratio_group="g")]
    assert ratio() == 1 and ratio() == 0
    finish()
    assert ratio() == 0
    rows[:] = []
    ratio()
    rows[:] = [torrent(ratio_group="g")]
    assert ratio() == 1
    finish("failed")
    assert ratio() == 0


def test_unknown_private_flag_never_removes_data(rows, monkeypatch):
    ratio_group(action="remove_data", ignore_private=1)
    rows[:] = [torrent(ratio_group="g")]

    class Down:
        def multicall(self, *args):
            raise rtorrent.RtorrentUnavailableError("down")

    monkeypatch.setattr(rtorrent, "client_for", lambda profile: Down())
    with pytest.raises(rtorrent.RtorrentUnavailableError):
        ratio()
    assert finish() == []


def test_feed_with_entities_is_rejected():
    with pytest.raises(ValueError):
        rss.parse_feed(b'<!DOCTYPE x [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>')


def test_atom_feed():
    feed = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title><published>2024-05-01T10:00:00+02:00</published>
    <link rel="alternate" href="http://x/page"/><link rel="enclosure" href="http://x/a.torrent"/></entry></feed>"""
    item = rss.parse_feed(feed)[0]
    assert item["link"] == "http://x/a.torrent" and item["published_at"] == "2024-05-01T08:00:00+00:00"


def test_feed_item_that_cannot_be_added_is_tried_less_often(rows, monkeypatch):
    with db.connect() as conn:
        for table in ("rss_feeds", "rss_rules", "rss_history"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT INTO rss_feeds(id,profile_id,name,url,enabled,interval_minutes,created_at,updated_at) VALUES(1,1,'f','http://x',1,30,'2020','2020')")
        conn.execute("INSERT INTO rss_rules(id,profile_id,name,pattern,save_path,start,enabled,created_at,updated_at) VALUES(1,1,'r','.*','/data',1,1,'2020','2020')")
    monkeypatch.setattr(rss, "fetch_feed", lambda url: [{"title": "a", "link": "http://x/a", "size": 0, "category": ""}, {"title": "b", "link": "", "size": 0, "category": ""}])

    def check():
        with db.connect() as conn:
            conn.execute("UPDATE rss_feeds SET next_check_at=NULL")
        queued = rss.check(PROFILE, user_id=1, only_due=True, system_execution=True)["queued"]
        with db.connect() as conn:
            for job in conn.execute("SELECT * FROM jobs WHERE status='pending'").fetchall():
                rss.record_job_result(job["id"], job, json.loads(job["payload_json"]), False, error="rejected")
                conn.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
        return queued

    def age(minutes):
        with db.connect() as conn:
            conn.execute("UPDATE rss_history SET created_at=?", ((rss.datetime.now(rss.timezone.utc) - rss.timedelta(minutes=minutes)).isoformat(timespec="seconds"),))

    assert check() == 1 and check() == 0
    age(31)
    assert check() == 1
    age(31)
    assert check() == 0
    age(61)
    assert check() == 1
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM rss_history WHERE status='skipped'").fetchone()["n"] == 1
