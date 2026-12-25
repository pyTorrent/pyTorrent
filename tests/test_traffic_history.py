"""History charts: local time, no lost data at the edges, and compaction that keeps the totals."""
from datetime import datetime, timedelta, timezone

import pytest

from pytorrent import db
from pytorrent.services import traffic_history as th

NOW = datetime(2026, 1, 10, 12, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clean():
    db.init_db()
    with db.connect() as conn:
        conn.execute("DELETE FROM traffic_history")
    th._LAST_WRITE.clear()
    th._PENDING.clear()


def add(minutes_ago, total, rate=100, **values):
    row = {"profile_id": 1, "down_rate": rate, "up_rate": 0, "total_down": total, "total_up": 0, "sample_count": 1,
           "created_at": (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds"), **values}
    with db.connect() as conn:
        conn.execute(f"INSERT INTO traffic_history({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def total(result):
    return sum(row["downloaded"] for row in result["rows"])


def test_the_first_point_counts_the_data_since_the_row_before_the_range():
    add(16.5, 1000)
    add(14.5, 1500)
    add(13.5, 1700)
    result = th.history(1, "15m", now=NOW)
    assert [row["downloaded"] for row in result["rows"]] == [500, 200]
    assert result["rows"][0]["time"] % 60 == 0 and result["bucket_seconds"] == 60


def test_days_start_at_local_midnight():
    # 23:30 UTC on 8 January is already 9 January one hour to the east.
    add(37 * 60, 10, downloaded=10)
    add(13 * 60 + 40, 25, downloaded=15)  # 22:50 UTC, 23:50 local
    for zone in ({"tz_name": "Etc/GMT-1"}, {"tz_name": "No/Such", "tz_offset": 60}):
        rows = th.history(1, "30d", now=NOW, **zone)["rows"]
        assert [(row["bucket"][:10], row["downloaded"]) for row in rows] == [("2026-01-09", 25)]
    assert len(th.history(1, "30d", now=NOW)["rows"]) == 2


def test_compaction_keeps_totals_and_hours():
    for i in range(3 * 24 * 6):
        add(3 * 24 * 60 - i * 10, i * 7)
    before = total(th.history(1, "7d", now=NOW))
    with db.connect() as conn:
        th.compact_for_charts(conn, now=NOW)
        count = conn.execute("SELECT COUNT(*) AS n FROM traffic_history").fetchone()["n"]
    result = th.history(1, "7d", now=NOW)
    assert total(result) == before == (3 * 24 * 6 - 1) * 7
    assert count < 3 * 24 * 6 and result["bucket"] == "hour" and len(result["rows"]) >= 72
    assert th.history(1, "24h", now=NOW)["bucket_seconds"] == 900


def test_rows_merged_by_an_older_version_use_longer_points():
    add(40 * 60, 100, downloaded=100, sample_count=1440)
    add(5, 130)
    result = th.history(1, "7d", now=NOW, tz_name="Etc/GMT-14")
    assert result["bucket"] == "day" and result["rows"][0]["bucket"][:10] == "2026-01-08"
    add(5 * 60, 100, downloaded=5, sample_count=60)
    assert th.history(1, "24h", now=NOW)["bucket_seconds"] == 3600


def test_stored_speed_is_the_mean_of_the_minute(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(th, "_now_ts", lambda: clock[0])
    th.record(1, 100, 10, 0, 0)
    for rate in (0, 300, 600):
        clock[0] += 20
        th.record(1, rate, 0, 0, 0)
    with db.connect() as conn:
        assert [row["down_rate"] for row in conn.execute("SELECT down_rate FROM traffic_history ORDER BY id")] == [100, 300]
