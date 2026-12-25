"""Smart Queue decisions. build_plan is pure, so no database and no rTorrent are needed."""
from pytorrent.services import smart_queue as sq

NOW = 1_000_000.0


def settings(**values):
    return {**sq._default_settings(1), "enabled": 1, "max_active_downloads": 2, **values}


def context(**values):
    return {"excluded": set(), "grace": set(), "timers": {}, "holds": {}, **values}


def torrent(name, running=False, **values):
    row = {"hash": name, "name": name, "state": int(running), "active": int(running), "complete": 0, "hashing": 0, "after_check": "",
           "paused": False, "status": "Downloading" if running else "Stopped", "label": "", "progress": 0, "priority": 2,
           "seeds": 5, "peers": 5, "down_rate": 0, "up_rate": 0, "last_activity": 0, "created": 1}
    return {**row, **values}


def names(rows):
    return [row["hash"] for row in rows]


def plan(rows, ctx=None, mode=sq.MODE_FULL, **values):
    return sq.build_plan(settings(**values), rows, ctx or context(), mode=mode, now_ts=NOW)


def test_fills_free_slots_with_the_best_candidates():
    result = plan([torrent("run", True), torrent("new"), torrent("half", progress=50), torrent("high", priority=3), torrent("off", priority=0)])
    assert names(result["start"]) == ["high"]
    assert names(result["waiting"]) == ["half", "new"]


def test_paused_checking_failed_and_finished_torrents_are_left_alone():
    rows = [
        torrent("paused", True, paused=True, active=0, status="Paused"),
        torrent("checking", True, active=0, hashing=1, status="Checking"),
        torrent("restoring", after_check="paused:0"),
        torrent("broken", True, active=0, status="Error"),
        torrent("done", complete=1),
    ]
    result = plan(rows)
    assert not result["running"] and not result["start"] and not result["overflow"]
    assert result["checking"] == 2


def test_over_the_limit_stops_the_least_finished():
    rows = [torrent("a", True, progress=90), torrent("b", True, progress=10), torrent("c", True, progress=50)]
    assert names(plan(rows)["overflow"]) == ["b"]
    assert plan(rows, mode=sq.MODE_REFILL)["overflow"] == []


def test_stalled_is_replaced_only_when_somebody_waits():
    rows = [torrent("dead", True, seeds=0), torrent("ok", True, down_rate=100000)]
    timers = context(timers={"dead": NOW - 1000})
    assert plan(rows, timers)["replaced"] == []
    result = plan(rows + [torrent("next")], timers)
    assert names(result["replaced"]) == ["dead"] and names(result["start"]) == ["next"]
    grace = context(timers={"dead": NOW - 1000}, grace={"dead"})
    assert plan(rows + [torrent("next")], grace)["replaced"] == []


def test_recent_transfer_is_not_stalled():
    rows = [torrent("slow", True, seeds=0, last_activity=int(NOW) - 20), torrent("dead", True, seeds=0)]
    assert set(plan(rows)["timers"]) == {"dead"}


def test_failed_starts_do_not_block_the_queue():
    rows = [torrent("bad", priority=3), torrent("good")]
    held = context(holds={"bad": {"reason": sq.HOLD_START_FAILED, "retry_at": NOW + 60}})
    assert names(plan(rows, held, max_active_downloads=1)["start"]) == ["good"]
    due = context(holds={"bad": {"reason": sq.HOLD_START_FAILED, "retry_at": NOW - 1}})
    assert names(plan(rows, due, max_active_downloads=1)["start"]) == ["bad"]


def test_stalled_torrents_get_another_try_only_in_unused_slots():
    label = sq.SMART_QUEUE_STALLED_LABEL
    rows = [torrent("old", label=label), torrent("older", label=label), torrent("unknown", label=label), torrent("next")]
    holds = context(holds={
        "old": {"reason": sq.HOLD_STALLED, "retry_at": NOW - 1}, "older": {"reason": sq.HOLD_STALLED, "retry_at": NOW - 9}})
    result = plan(rows, holds, max_active_downloads=2)
    assert names(result["start"]) == ["next"] and names(result["retry"]) == ["older"]
    assert plan(rows, holds, max_active_downloads=5, stalled_retry_minutes=0)["retry"] == []


def test_excluded_torrents_use_no_slot():
    rows = [torrent("mine", True), torrent("next")]
    result = plan(rows, context(excluded={"mine"}), max_active_downloads=1)
    assert names(result["start"]) == ["next"] and not result["overflow"]


def test_surge_starts_above_the_limit():
    rows = [torrent("a", True), torrent("b", True)] + [torrent(f"n{i}") for i in range(5)]
    result = plan(rows, mode=sq.MODE_SURGE, surge_refill_batch_size=3)
    assert len(result["start"]) == 3 and not result["overflow"]


def test_start_next_puts_a_torrent_first():
    label = sq.SMART_QUEUE_STALLED_LABEL
    rows = [torrent("high", priority=3), torrent("second"), torrent("first", label=label), torrent("gone", label=label)]
    asked = context(holds={"first": {"reason": sq.HOLD_START_NEXT, "retry_at": NOW + 5}, "second": {"reason": sq.HOLD_START_NEXT, "retry_at": NOW + 6}})
    result = plan(rows, asked)
    assert names(result["start"]) == ["first", "second"] and names(result["waiting"]) == ["high"] and names(result["parked"]) == ["gone"]
    # It takes the next free slot, it does not push out a running torrent.
    busy = [torrent("a", True, down_rate=9000), torrent("b", True, down_rate=9000)]
    result = plan(busy + rows, asked)
    assert not result["start"] and not result["overflow"] and names(result["ready"])[:2] == ["first", "second"]


def test_damaged_torrent_is_never_started():
    rows = [dict(torrent("damaged"), missing_data=True), torrent("waiting")]
    result = plan(rows)
    assert [item["hash"] for item in result["start"]] == [torrent("waiting")["hash"]]
