from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo
from ..config import TRAFFIC_HISTORY_RETENTION_DAYS
from ..db import connect, utcnow
from . import retention

_LAST_WRITE: dict[int, float] = {}
_PENDING: dict[int, list[int]] = {}  # speed samples since the last write: count, sum down, sum up
WRITE_EVERY_SECONDS = 60
# One row per minute for a day and one per hour for 90 days is about 3600 small rows per profile.
MINUTE_RESOLUTION_HOURS = 24
HOURLY_RESOLUTION_HOURS = 91 * 24
DAY = 86400
# Length of a range and of one point on its chart, in seconds.
RANGES = {
    "15m": (900, 60), "1h": (3600, 60), "3h": (3 * 3600, 60), "6h": (6 * 3600, 300), "24h": (DAY, 900),
    "7d": (7 * DAY, 3600), "30d": (30 * DAY, DAY), "90d": (90 * DAY, DAY),
}


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def record(profile_id: int, down_rate: int = 0, up_rate: int = 0, total_down: int = 0, total_up: int = 0, force: bool = False) -> None:
    """Store compact transfer samples. One sample per minute per profile keeps SQLite small."""
    profile_id = int(profile_id)
    now_ts = _now_ts()
    pending = _PENDING.setdefault(profile_id, [0, 0, 0])
    pending[0] += 1
    pending[1] += int(down_rate or 0)
    pending[2] += int(up_rate or 0)
    if not force and now_ts - _LAST_WRITE.get(profile_id, 0.0) < WRITE_EVERY_SECONDS:
        return
    _LAST_WRITE[profile_id] = now_ts
    # The mean of all samples since the last write; a single one would show a random moment of the minute.
    count, down_sum, up_sum = _PENDING.pop(profile_id)
    with connect() as conn:
        conn.execute(
            "INSERT INTO traffic_history(profile_id,down_rate,up_rate,total_down,total_up,created_at) VALUES(?,?,?,?,?,?)",
            (profile_id, round(down_sum / count), round(up_sum / count), int(total_down or 0), int(total_up or 0), utcnow()),
        )
    retention.cleanup()


def _row_value(row: Any, key: str, index: int, default: Any = 0) -> Any:
    # connect() uses dict_factory, so SQLite rows are dicts. The fallback keeps
    # this function compatible with tuple/list rows in tests or future refactors.
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return default


def _floor_hour(value: datetime) -> datetime:
    # Note: Hourly compaction starts only after a complete chart hour is outside the minute-resolution window.
    return value.replace(minute=0, second=0, microsecond=0)


def _floor_day(value: datetime) -> datetime:
    # Note: Daily compaction keeps the entire calendar day that can still intersect the 24-hour chart range.
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _compact_tier(conn: Any, cutoff: datetime, bucket_format: str) -> dict[str, int]:
    # Note: One persisted row replaces a completed bucket while preserving weighted speed averages and exact transfer deltas across counter resets.
    cutoff_s = cutoff.isoformat(timespec="seconds")
    conn.execute("DROP TABLE IF EXISTS temp._traffic_history_rollup")
    conn.execute(
        """
        CREATE TEMP TABLE _traffic_history_rollup (
          keep_id INTEGER PRIMARY KEY,
          profile_id INTEGER NOT NULL,
          bucket_key TEXT NOT NULL,
          avg_down_rate INTEGER NOT NULL,
          avg_up_rate INTEGER NOT NULL,
          downloaded INTEGER NOT NULL,
          uploaded INTEGER NOT NULL,
          sample_count INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO _traffic_history_rollup(
          keep_id, profile_id, bucket_key, avg_down_rate, avg_up_rate,
          downloaded, uploaded, sample_count
        )
        WITH ordered AS (
          SELECT
            id,
            profile_id,
            down_rate,
            up_rate,
            total_down,
            total_up,
            downloaded,
            uploaded,
            CASE WHEN COALESCE(sample_count, 1) > 0 THEN COALESCE(sample_count, 1) ELSE 1 END AS weight,
            created_at,
            LAG(total_down) OVER (PARTITION BY profile_id ORDER BY created_at, id) AS prev_total_down,
            LAG(total_up) OVER (PARTITION BY profile_id ORDER BY created_at, id) AS prev_total_up
          FROM traffic_history
        ), candidates AS (
          SELECT *, strftime(?, created_at) AS bucket_key
          FROM ordered
          WHERE created_at < ?
        )
        SELECT
          MAX(id) AS keep_id,
          profile_id,
          bucket_key,
          CAST(ROUND(SUM(CAST(down_rate AS REAL) * weight) / SUM(weight)) AS INTEGER) AS avg_down_rate,
          CAST(ROUND(SUM(CAST(up_rate AS REAL) * weight) / SUM(weight)) AS INTEGER) AS avg_up_rate,
          CAST(SUM(
            CASE
              WHEN downloaded IS NOT NULL THEN CASE WHEN downloaded > 0 THEN downloaded ELSE 0 END
              WHEN prev_total_down IS NOT NULL AND total_down >= prev_total_down THEN total_down - prev_total_down
              ELSE 0
            END
          ) AS INTEGER) AS downloaded,
          CAST(SUM(
            CASE
              WHEN uploaded IS NOT NULL THEN CASE WHEN uploaded > 0 THEN uploaded ELSE 0 END
              WHEN prev_total_up IS NOT NULL AND total_up >= prev_total_up THEN total_up - prev_total_up
              ELSE 0
            END
          ) AS INTEGER) AS uploaded,
          CAST(SUM(weight) AS INTEGER) AS sample_count
        FROM candidates
        WHERE bucket_key IS NOT NULL
        GROUP BY profile_id, bucket_key
        HAVING COUNT(*) > 1
        """,
        (bucket_format, cutoff_s),
    )
    conn.execute("CREATE INDEX _traffic_history_rollup_bucket ON _traffic_history_rollup(profile_id, bucket_key)")
    bucket_row = conn.execute("SELECT COUNT(*) AS count FROM _traffic_history_rollup").fetchone()
    bucket_count = int(_row_value(bucket_row, "count", 0, 0) or 0)
    if not bucket_count:
        conn.execute("DROP TABLE temp._traffic_history_rollup")
        return {"buckets": 0, "deleted": 0}

    conn.execute(
        """
        UPDATE traffic_history
        SET
          down_rate=(SELECT avg_down_rate FROM _traffic_history_rollup WHERE keep_id=traffic_history.id),
          up_rate=(SELECT avg_up_rate FROM _traffic_history_rollup WHERE keep_id=traffic_history.id),
          downloaded=(SELECT downloaded FROM _traffic_history_rollup WHERE keep_id=traffic_history.id),
          uploaded=(SELECT uploaded FROM _traffic_history_rollup WHERE keep_id=traffic_history.id),
          sample_count=(SELECT sample_count FROM _traffic_history_rollup WHERE keep_id=traffic_history.id)
        WHERE id IN (SELECT keep_id FROM _traffic_history_rollup)
        """
    )
    cur = conn.execute(
        """
        DELETE FROM traffic_history
        WHERE created_at < ?
          AND EXISTS (
            SELECT 1
            FROM _traffic_history_rollup AS rollup
            WHERE rollup.profile_id=traffic_history.profile_id
              AND rollup.bucket_key=strftime(?, traffic_history.created_at)
              AND rollup.keep_id<>traffic_history.id
          )
        """,
        (cutoff_s, bucket_format),
    )
    deleted = int(cur.rowcount or 0)
    conn.execute("DROP TABLE temp._traffic_history_rollup")
    return {"buckets": bucket_count, "deleted": deleted}


def compact_for_charts(conn: Any, now: datetime | None = None) -> dict[str, int]:
    # Note: Housekeeping keeps only the finest persisted resolution still required by the History chart ranges.
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)
    hourly_cutoff = _floor_hour(current - timedelta(hours=MINUTE_RESOLUTION_HOURS))
    daily_cutoff = _floor_day(current - timedelta(hours=HOURLY_RESOLUTION_HOURS))
    hourly = _compact_tier(conn, hourly_cutoff, "%Y-%m-%dT%H")
    daily = _compact_tier(conn, daily_cutoff, "%Y-%m-%d")
    return {
        "hourly_buckets": hourly["buckets"],
        "daily_buckets": daily["buckets"],
        "deleted": hourly["deleted"] + daily["deleted"],
    }


def _timezone(name: str, offset_minutes: int) -> Any:
    """The browser's time zone. A system without time zone data still gets the browser's current offset."""
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return timezone(timedelta(minutes=max(-1439, min(1439, offset_minutes))))


def history(profile_id: int, range_name: str = "7d", tz_name: str = "", tz_offset: int = 0, now: datetime | None = None) -> dict[str, Any]:
    """Return average speeds and moved data per chart point. ``time`` is the start of a point in Unix seconds."""
    if range_name not in RANGES:
        range_name = "7d"
    length, step = RANGES[range_name]
    zone = _timezone(tz_name, tz_offset)
    end = now or datetime.now(timezone.utc)
    start = end.timestamp() - length

    def day_start(value: datetime) -> float:
        return value.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    # Whole points only: half a day at the left edge would look like a slow day.
    start = day_start(datetime.fromtimestamp(start, zone)) if step == DAY else start - start % step
    start_s = datetime.fromtimestamp(start, timezone.utc).isoformat(timespec="seconds")
    with connect() as conn:
        raw = conn.execute(
            """
            SELECT down_rate, up_rate, total_down, total_up, downloaded, uploaded, sample_count, created_at
            FROM traffic_history
            WHERE profile_id=? AND created_at >= ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(profile_id), start_s),
        ).fetchall()
        before = conn.execute(
            "SELECT total_down, total_up FROM traffic_history WHERE profile_id=? AND created_at < ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (int(profile_id), start_s),
        ).fetchone()

    # Rows merged by an older version may cover more time than one point; the chart then uses longer points.
    widest = max((int(_row_value(r, "sample_count", 6, 1) or 1) for r in raw), default=1)
    if widest > 90:
        step = DAY
    elif widest > max(3, step / 60 * 1.5):
        step = max(step, 3600)

    points: dict[float, dict[str, Any]] = {}
    prev_down = _row_value(before, "total_down", 0, None) if before else None
    prev_up = _row_value(before, "total_up", 1, None) if before else None
    for r in raw:
        try:
            dt = datetime.fromisoformat(str(_row_value(r, "created_at", 7, "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        weight = max(1, int(_row_value(r, "sample_count", 6, 1) or 1))
        if step == DAY:
            # A row that covers a whole day belongs to its UTC date, not to the local date of its last sample.
            local = datetime(dt.year, dt.month, dt.day, tzinfo=zone) if weight > 90 else dt.astimezone(zone)
            at = day_start(local)
        else:
            at = dt.timestamp() - dt.timestamp() % step
        item = points.setdefault(at, {"time": int(at), "bucket": datetime.fromtimestamp(at, zone).isoformat(timespec="minutes"),
                                      "avg_down_rate": 0, "avg_up_rate": 0, "downloaded": 0, "uploaded": 0, "samples": 0})
        item["avg_down_rate"] += int(_row_value(r, "down_rate", 0, 0) or 0) * weight
        item["avg_up_rate"] += int(_row_value(r, "up_rate", 1, 0) or 0) * weight
        item["samples"] += weight
        total_down, total_up = int(_row_value(r, "total_down", 2, 0) or 0), int(_row_value(r, "total_up", 3, 0) or 0)
        for key, stored, total, previous in (
            ("downloaded", _row_value(r, "downloaded", 4, None), total_down, prev_down),
            ("uploaded", _row_value(r, "uploaded", 5, None), total_up, prev_up),
        ):
            if stored is not None:
                item[key] += max(0, int(stored))
            elif previous is not None and total >= previous:
                item[key] += total - previous
        prev_down, prev_up = total_down, total_up

    rows = [points[at] for at in sorted(points)]
    for item in rows:
        item["avg_down_rate"] = round(item["avg_down_rate"] / item["samples"])
        item["avg_up_rate"] = round(item["avg_up_rate"] / item["samples"])
    return {"range": range_name, "bucket": "day" if step == DAY else "hour" if step == 3600 else "minute", "bucket_seconds": step,
            "start": int(start), "end": int(end.timestamp()), "retention_days": TRAFFIC_HISTORY_RETENTION_DAYS, "rows": rows}
