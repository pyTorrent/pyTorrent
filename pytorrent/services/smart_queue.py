"""Smart Queue: keep a limited number of downloads running and rotate the ones that do not progress.

One pass has three separate steps, so each can be reasoned about and tested on its own:

1. ``load_context`` reads settings, exclusions, timers and retry times from the database.
2. ``build_plan`` decides, without any side effects, what to stop and start. The dry run uses the same function.
3. ``_execute`` applies the plan in small batches. Every change is checked against the live
   torrent state right before it is made, because the poller snapshot can be seconds old.
"""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Any
import json
import os
import threading
import time
from xmlrpc.client import Fault
from ..config import BASE_DIR, SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL
from ..db import connect, default_user_id, utcnow
from . import rtorrent
from .preferences import active_profile
from .rtorrent import state as torrent_state

MODE_FULL = 'full'
MODE_REFILL = 'refill'
MODE_SURGE = 'surge'
HOLD_STALLED = 'stalled'
HOLD_START_FAILED = 'start_failed'
HOLD_START_NEXT = 'start_next'  # the user moved this torrent to the front; retry_at is the time of the request
STATUS_LIST_LIMIT = 50

# Opening files can take rTorrent a while, and it answers nobody meanwhile, so batches stay small.
START_BATCH_SIZE = 25
STOP_BATCH_SIZE = 50
START_BACKOFF_SECONDS = 600
START_BACKOFF_MAX_SECONDS = 6 * 3600
HISTORY_LIST_LIMIT = 200
MANUAL_CHECK_LOCK_TIMEOUT = 60.0
SMART_QUEUE_DIAGNOSTICS_LOG = BASE_DIR / 'data' / 'smart_queue.log'

_profile_locks: dict[int, threading.Lock] = {}
_profile_locks_guard = threading.Lock()


def _profile_lock(profile_id: int) -> threading.Lock:
    """Only one pass per profile: two overlapping passes would each fill the same free slots."""
    with _profile_locks_guard:
        return _profile_locks.setdefault(int(profile_id), threading.Lock())


def _diagnostics_mode() -> str:
    raw = os.getenv('PYTORRENT_SMART_QUEUE_DIAGNOSTICS', 'none').strip().lower()
    if raw in {'short', 'debug'}:
        return raw
    return 'debug' if raw in {'1', 'true', 'yes', 'on', 'full'} else 'none'


def _diagnostics_max_items() -> int:
    try:
        return max(1, int(os.getenv('PYTORRENT_SMART_QUEUE_DIAGNOSTICS_MAX_ITEMS', '200')))
    except (TypeError, ValueError):
        return 200


def _compact(value: Any, limit: int = HISTORY_LIST_LIMIT) -> Any:
    """Cut long lists, so one pass over thousands of torrents cannot bloat the database."""
    if isinstance(value, dict):
        return {key: _compact(item, limit) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_compact(item, limit) for item in list(value)[:limit]]
    return value


def _diagnostics_write(event: str, summary: dict[str, Any], debug: dict[str, Any] | None = None) -> None:
    mode = _diagnostics_mode()
    if mode == 'none':
        return
    limit = _diagnostics_max_items()
    payload: dict[str, Any] = {'timestamp': utcnow(), 'event': event, 'mode': mode, **_compact(summary, limit)}
    if mode == 'debug' and debug:
        payload['debug'] = _compact(debug, limit)
    try:
        SMART_QUEUE_DIAGNOSTICS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with SMART_QUEUE_DIAGNOSTICS_LOG.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True) + '\n')
    except Exception:
        # Diagnostics must never break Smart Queue execution.
        return


def _ts(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except Exception:
        return 0.0


def _int_setting(data: dict[str, Any], current: dict[str, Any], key: str, default: int, minimum: int = 0) -> int:
    raw = data.get(key) if key in data else current.get(key)
    try:
        return max(minimum, int(raw if raw is not None and raw != '' else default))
    except (TypeError, ValueError):
        return max(minimum, int(default))


def _default_settings(profile_id: int) -> dict[str, Any]:
    return {
        'profile_id': profile_id,
        'enabled': 0,
        'max_active_downloads': 5,
        'stalled_seconds': 300,
        'min_speed_bytes': 1024,
        'min_seeds': 1,
        'min_peers': 0,
        'ignore_seed_peer': 0,
        'ignore_speed': 0,
        'enforce_active_limit_immediately': 1,
        'manage_stopped': 1,
        'cooldown_minutes': 10,
        'last_run_at': None,
        'refill_enabled': 1,
        'refill_interval_minutes': 0,
        'last_refill_at': None,
        'surge_refill_enabled': 0,
        'surge_refill_interval_minutes': 1440,
        'surge_refill_batch_size': 2000,
        'last_surge_refill_at': None,
        'stop_batch_size': 50,
        'start_grace_seconds': 900,
        'protect_active_below_cap': 1,
        'prefer_partial_progress': 1,
        'auto_stop_idle': 0,
        'stalled_retry_minutes': 720,
        'updated_at': utcnow(),
    }


def get_settings(profile_id: int, user_id: int | None = None) -> dict[str, Any]:
    with connect() as conn:
        row = conn.execute(
            'SELECT * FROM smart_queue_settings WHERE profile_id=?',
            (profile_id,),
        ).fetchone()
    settings = dict(row or _default_settings(profile_id))
    return settings


def save_settings(profile_id: int, data: dict[str, Any], user_id: int | None = None) -> dict[str, Any]:
    current = get_settings(profile_id, user_id)
    settings = {
        'enabled': 1 if data.get('enabled', current.get('enabled')) else 0,
        'max_active_downloads': _int_setting(data, current, 'max_active_downloads', 5, 1),
        'stalled_seconds': _int_setting(data, current, 'stalled_seconds', 300, 30),
        'min_speed_bytes': _int_setting(data, current, 'min_speed_bytes', 0, 0),
        'min_seeds': _int_setting(data, current, 'min_seeds', 0, 0),
        # Note: Min peers is optional; when set, stalled detection requires low speed, low seeds and low peers.
        'min_peers': _int_setting(data, current, 'min_peers', 0, 0),
        # Note: Ignore seed/peer removes source counts from stalled detection; start attempts do not rely on stale source counts.
        'ignore_seed_peer': 1 if data.get('ignore_seed_peer', current.get('ignore_seed_peer')) else 0,
        # Note: Ignore speed removes low transfer rate from stalled detection; with both ignores enabled only the stalled timer matters.
        'ignore_speed': 1 if data.get('ignore_speed', current.get('ignore_speed')) else 0,
        # Note: Immediate active-limit enforcement may bypass Max stops per check only for overflow above the configured target.
        'enforce_active_limit_immediately': 1 if data.get('enforce_active_limit_immediately', current.get('enforce_active_limit_immediately', 1)) else 0,
        # Note: Compatibility field retained; enabled Smart Queue always manages stopped torrents and never manages user-paused torrents.
        'manage_stopped': 1,
        # Note: User-visible cooldown limits noisy Smart Queue runs while manual checks can still force execution.
        'cooldown_minutes': _int_setting(data, current, 'cooldown_minutes', 10, 1),
        # Note: Limits one Smart Queue pass from stopping too many stalled items at once.
        'stop_batch_size': _int_setting(data, current, 'stop_batch_size', 50, 1),
        # Note: Newly queue-started torrents are protected from stalled detection while rTorrent and trackers settle.
        'start_grace_seconds': _int_setting(data, current, 'start_grace_seconds', 900, 0),
        # Note: When below the target cap, prefer refilling first instead of reducing active slots by stopping stalled downloads.
        'protect_active_below_cap': 1 if data.get('protect_active_below_cap', current.get('protect_active_below_cap', 1)) else 0,
        # Note: Prefer partially downloaded stopped torrents so Smart Queue finishes existing work before opening fresh downloads.
        'prefer_partial_progress': 1 if data.get('prefer_partial_progress', current.get('prefer_partial_progress', 1)) else 0,
        # Note: Optional safety valve that disables Smart Queue when there are no active or waiting downloads to manage.
        'auto_stop_idle': 1 if data.get('auto_stop_idle', current.get('auto_stop_idle', 0)) else 0,
        # Note: Stalled torrents get another chance after this time, but only in slots nobody else needs. 0 keeps them stopped.
        'stalled_retry_minutes': _int_setting(data, current, 'stalled_retry_minutes', 720, 0),
    }
    refill_mode = str(data.get('refill_mode') or '').strip().lower()
    if refill_mode not in {'auto', 'custom', 'off'}:
        if not int(current.get('refill_enabled') or 0):
            refill_mode = 'off'
        elif int(current.get('refill_interval_minutes') or 0) > 0:
            refill_mode = 'custom'
        else:
            refill_mode = 'auto'
    # Note: Refill can be disabled, use the existing poller cadence, or run on a user-defined minute interval.
    settings['refill_enabled'] = 0 if refill_mode == 'off' else 1
    settings['refill_interval_minutes'] = _int_setting(data, current, 'refill_interval_minutes', 5, 1) if refill_mode == 'custom' else 0
    # Note: Surge refill is a separate periodic over-cap starter; it never changes the normal target limit.
    settings['surge_refill_enabled'] = 1 if data.get('surge_refill_enabled', current.get('surge_refill_enabled', 0)) else 0
    settings['surge_refill_interval_minutes'] = _int_setting(data, current, 'surge_refill_interval_minutes', 1440, 1)
    settings['surge_refill_batch_size'] = _int_setting(data, current, 'surge_refill_batch_size', 2000, 1)
    values = {'profile_id': int(profile_id), **settings, 'updated_at': utcnow()}
    columns = list(values)
    updates = ', '.join(f'{name}=excluded.{name}' for name in columns if name != 'profile_id')
    with connect() as conn:
        conn.execute(
            f"INSERT INTO smart_queue_settings({','.join(columns)}) VALUES({','.join('?' for _ in columns)}) "
            f"ON CONFLICT(profile_id) DO UPDATE SET {updates}",
            tuple(values[name] for name in columns),
        )
    return get_settings(profile_id, user_id)


def list_exclusions(profile_id: int, user_id: int | None = None) -> list[dict[str, Any]]:
    with connect() as conn:
        return conn.execute(
            'SELECT * FROM smart_queue_exclusions WHERE profile_id=? ORDER BY created_at DESC',
            (profile_id,),
        ).fetchall()


def set_exclusions(profile_id: int, hashes: list[str], excluded: bool, reason: str = '') -> None:
    now = utcnow()
    with connect() as conn:
        if excluded:
            conn.executemany(
                'INSERT OR REPLACE INTO smart_queue_exclusions(profile_id,torrent_hash,reason,created_at) VALUES(?,?,?,?)',
                [(profile_id, torrent_hash, reason, now) for torrent_hash in hashes],
            )
        else:
            conn.executemany(
                'DELETE FROM smart_queue_exclusions WHERE profile_id=? AND torrent_hash=?',
                [(profile_id, torrent_hash) for torrent_hash in hashes],
            )


def set_exclusion(profile_id: int, torrent_hash: str, excluded: bool, reason: str = '') -> None:
    set_exclusions(profile_id, [torrent_hash], excluded, reason)



def add_history(profile_id: int, event: str, paused: list[str] | None = None, resumed: list[str] | None = None, checked: int = 0, details: dict[str, Any] | None = None, user_id: int | None = None) -> None:
    paused = paused or []
    resumed = resumed or []
    details = details or {}
    with connect() as conn:
        conn.execute(
            'INSERT INTO smart_queue_history(profile_id,event,paused_count,resumed_count,checked_count,details_json,created_at) VALUES(?,?,?,?,?,?,?)',
            (profile_id, event, len(paused), len(resumed), int(checked or 0), json.dumps({**_compact(details), 'paused': paused[:HISTORY_LIST_LIMIT], 'resumed': resumed[:HISTORY_LIST_LIMIT]}), utcnow()),
        )

def list_history(profile_id: int, user_id: int | None = None, limit: int = 30) -> list[dict[str, Any]]:
    with connect() as conn:
        return conn.execute(
            'SELECT * FROM smart_queue_history WHERE profile_id=? ORDER BY id DESC LIMIT ?',
            (profile_id, max(1, min(int(limit or 30), 100))),
        ).fetchall()


def clear_history(profile_id: int, user_id: int | None = None) -> int:
    """Delete Smart Queue history rows for the current profile and return the removed count."""
    # Note: Manual cleanup only removes audit history; settings, exclusions and pending queue state stay untouched.
    with connect() as conn:
        row = conn.execute(
            'SELECT COUNT(*) AS count FROM smart_queue_history WHERE profile_id=?',
            (profile_id,),
        ).fetchone()
        count = int((row or {}).get('count') or 0)
        conn.execute(
            'DELETE FROM smart_queue_history WHERE profile_id=?',
            (profile_id,),
        )
    return count


def count_history(profile_id: int, user_id: int | None = None) -> int:
    with connect() as conn:
        row = conn.execute(
            'SELECT COUNT(*) AS count FROM smart_queue_history WHERE profile_id=?',
            (profile_id,),
        ).fetchone()
    return int((row or {}).get('count') or 0)


def _latest_history_event(profile_id: int, user_id: int | None = None) -> str:
    """Return the newest Smart Queue history event for duplicate suppression."""
    # Note: Disabled Smart Queue should leave one waiting marker, not a poller-generated log stream.
    with connect() as conn:
        row = conn.execute(
            'SELECT event FROM smart_queue_history WHERE profile_id=? ORDER BY id DESC LIMIT 1',
            (profile_id,),
        ).fetchone()
    return str((row or {}).get('event') or '')


def _record_disabled_waiting_once(profile_id: int, user_id: int, details: dict[str, Any] | None = None) -> bool:
    """Record one disabled-state history row until Smart Queue runs or changes state again."""
    # Note: This keeps the UI audit trail useful without creating repeated disabled logs on every poll.
    if _latest_history_event(profile_id, user_id) in {'disabled_waiting_start', 'auto_stopped_idle'}:
        return False
    payload = {
        'decision': 'Smart Queue disabled, waiting for start',
        'enabled': False,
        **(details or {}),
    }
    add_history(profile_id, 'disabled_waiting_start', [], [], 0, payload, user_id)
    return True


def _excluded_hashes(profile_id: int, user_id: int | None = None) -> set[str]:
    return {r['torrent_hash'] for r in list_exclusions(profile_id)}


def _has_label(torrent: dict[str, Any], label: str) -> bool:
    return label in torrent_state.label_names(torrent.get('label'))


def _number(torrent: dict[str, Any], key: str) -> int:
    try:
        return int(torrent.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _is_checking(torrent: dict[str, Any]) -> bool:
    """A check is running, or pyTorrent has not yet restored the state from before the check."""
    return bool(_number(torrent, 'hashing') or torrent.get('after_check')) or str(torrent.get('status') or '') == 'Checking'


def is_running_download(torrent: dict[str, Any]) -> bool:
    """Return True for a torrent that occupies a download slot, whoever started it."""
    if _number(torrent, 'complete') or _is_checking(torrent) or torrent.get('paused'):
        return False
    # A storage error leaves state=1, but nothing is downloaded, so it must not block a slot.
    return bool(_number(torrent, 'state')) and str(torrent.get('status') or '') != 'Error'


def is_waiting_download(torrent: dict[str, Any]) -> bool:
    """Return True for a stopped, unfinished torrent that Smart Queue may start."""
    if torrent.get('missing_data'):
        # It was complete, and a check found damage. Only the user decides to download the data again.
        return False
    if _number(torrent, 'complete') or _is_checking(torrent) or torrent.get('paused') or _number(torrent, 'state'):
        return False
    # Priority "off" is the user's way to say that a torrent should not be downloaded.
    return _number(torrent, 'priority') > 0 if torrent.get('priority') is not None else True


def has_recent_transfer(torrent: dict[str, Any], stalled_seconds: int, now_ts: float | None = None) -> bool:
    """Return True when data moved now or within the stalled window."""
    if _number(torrent, 'down_rate') > 0 or _number(torrent, 'up_rate') > 0:
        return True
    last_activity = _number(torrent, 'last_activity')
    return last_activity > 0 and (now_ts or time.time()) - last_activity < max(1, int(stalled_seconds or 0))


def is_stalled(torrent: dict[str, Any], settings: dict[str, Any], now_ts: float | None = None) -> bool:
    """Return True when the stalled timer of a running torrent should be counting."""
    if has_recent_transfer(torrent, int(settings.get('stalled_seconds') or 300), now_ts):
        return False
    min_peers = int(settings.get('min_peers') or 0)
    slow = bool(settings.get('ignore_speed')) or _number(torrent, 'down_rate') <= int(settings.get('min_speed_bytes') or 0)
    few_sources = bool(settings.get('ignore_seed_peer')) or (
        _number(torrent, 'seeds') <= int(settings.get('min_seeds') or 0)
        and (min_peers <= 0 or _number(torrent, 'peers') <= min_peers)
    )
    return slow and few_sources


def stalled_timer_key(settings: dict[str, Any]) -> str:
    """Identify the stalled rules a timer was started with; other rules start a new timer."""
    keys = ('min_speed_bytes', 'min_seeds', 'min_peers', 'stalled_seconds', 'ignore_seed_peer', 'ignore_speed')
    return 'v6|' + '|'.join(f'{key}={int(settings.get(key) or 0)}' for key in keys)


def progress_value(torrent: dict[str, Any]) -> float:
    try:
        return max(0.0, min(100.0, float(torrent.get('progress') or 0)))
    except (TypeError, ValueError):
        return 0.0


def _start_sort_key(torrent: dict[str, Any], prefer_partial: bool) -> tuple:
    """Best candidate first: priority, started work, known sources, then the oldest torrent."""
    progress = progress_value(torrent)
    return (
        -_number(torrent, 'priority'),
        0 if prefer_partial and 0.0 < progress < 100.0 else 1,
        -progress if prefer_partial else 0.0,
        -_number(torrent, 'seeds'),
        -_number(torrent, 'peers'),
        _number(torrent, 'created') or 2**62,
        str(torrent.get('hash') or ''),
    )


def _overflow_sort_key(torrent: dict[str, Any], stalled_hashes: set[str]) -> tuple:
    """Torrents over the limit are stopped starting from the least finished one."""
    return (
        progress_value(torrent),
        0 if torrent['hash'] in stalled_hashes else 1,
        _number(torrent, 'down_rate'),
        _number(torrent, 'seeds'),
        _number(torrent, 'peers'),
        torrent['hash'],
    )


def _remaining(last: str | None, minutes: int) -> int:
    started = _ts(last)
    return max(0, int(started + minutes * 60 - time.time())) if started and minutes > 0 else 0


def cooldown_remaining(settings: dict[str, Any]) -> int:
    """Return seconds until the next automatic full pass."""
    return _remaining(settings.get('last_run_at'), max(1, int(settings.get('cooldown_minutes') or 10)))


def refill_remaining(settings: dict[str, Any]) -> int:
    if not int(settings.get('refill_enabled') or 0):
        return 0
    return _remaining(settings.get('last_refill_at'), int(settings.get('refill_interval_minutes') or 0))


def surge_refill_remaining(settings: dict[str, Any]) -> int:
    if not int(settings.get('surge_refill_enabled') or 0):
        return 0
    return _remaining(settings.get('last_surge_refill_at'), int(settings.get('surge_refill_interval_minutes') or 0))


def _refill_mode(settings: dict[str, Any]) -> str:
    if not int(settings.get('refill_enabled') or 0):
        return 'off'
    return 'custom' if int(settings.get('refill_interval_minutes') or 0) > 0 else 'auto'


def _timing(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        'refill_mode': _refill_mode(settings),
        'cooldown_remaining_seconds': cooldown_remaining(settings),
        'refill_remaining_seconds': refill_remaining(settings),
        'surge_refill_remaining_seconds': surge_refill_remaining(settings),
    }


def _mark_mode_run(profile_id: int, mode: str) -> None:
    column = {MODE_FULL: 'last_run_at', MODE_REFILL: 'last_refill_at', MODE_SURGE: 'last_surge_refill_at'}[mode]
    with connect() as conn:
        conn.execute(f'UPDATE smart_queue_settings SET {column}=? WHERE profile_id=?', (utcnow(), profile_id))


def load_torrents(profile: dict, snapshot: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Return torrent rows, reusing the poller snapshot when the caller has one."""
    if snapshot is not None:
        return [dict(torrent) for torrent in snapshot if torrent.get('hash')]
    from .torrent_cache import torrent_cache

    # rTorrent does not report the time of the last transfer; only the poller cache knows it.
    known = {row.get('hash'): _number(row, 'last_activity') for row in torrent_cache.snapshot(int(profile['id']))}
    rows = [torrent for torrent in rtorrent.list_torrents(profile) if torrent.get('hash')]
    for row in rows:
        row['last_activity'] = max(_number(row, 'last_activity'), known.get(row['hash'], 0))
    return rows


def load_context(profile_id: int, settings: dict[str, Any], now_ts: float) -> dict[str, Any]:
    """Read everything a plan needs from the database."""
    grace = max(0, int(settings.get('start_grace_seconds') or 0))
    timer_key = stalled_timer_key(settings)
    with connect() as conn:
        excluded = {row['torrent_hash'] for row in conn.execute('SELECT torrent_hash FROM smart_queue_exclusions WHERE profile_id=?', (profile_id,))}
        started = {row['torrent_hash']: _ts(row['started_at']) for row in conn.execute('SELECT torrent_hash, started_at FROM smart_queue_start_grace WHERE profile_id=?', (profile_id,))}
        timers = {
            row['torrent_hash']: _ts(row['first_stalled_at'])
            for row in conn.execute('SELECT torrent_hash, first_stalled_at, timer_key FROM smart_queue_stalled WHERE profile_id=?', (profile_id,))
            if row['timer_key'] == timer_key
        }
        holds = {row['torrent_hash']: dict(row) for row in conn.execute('SELECT * FROM smart_queue_holds WHERE profile_id=?', (profile_id,))}
    return {
        'excluded': excluded,
        'grace': {h for h, at in started.items() if now_ts - at < grace},
        'timers': timers,
        'holds': holds,
    }


def build_plan(settings: dict[str, Any], torrents: list[dict[str, Any]], context: dict[str, Any], *, mode: str = MODE_FULL, now_ts: float | None = None) -> dict[str, Any]:
    """Decide what to stop and what to start. Pure: no database, no rTorrent."""
    now_ts = time.time() if now_ts is None else now_ts
    excluded, grace, holds = context['excluded'], context['grace'], context['holds']
    max_active = max(1, int(settings.get('max_active_downloads') or 5))
    stalled_seconds = max(1, int(settings.get('stalled_seconds') or 300))
    retry_seconds = max(0, int(settings.get('stalled_retry_minutes') or 0)) * 60

    managed = [t for t in torrents if t.get('hash') and t['hash'] not in excluded]
    running = [t for t in managed if is_running_download(t)]
    waiting = [t for t in managed if is_waiting_download(t)]
    asked = {h: float(hold.get('retry_at') or 0) for h, hold in holds.items() if hold.get('reason') == HOLD_START_NEXT}
    parked = [t for t in waiting if _has_label(t, SMART_QUEUE_STALLED_LABEL) and t['hash'] not in asked]

    # Stalled timers. A freshly started torrent first gets time to announce and to find peers.
    timers: dict[str, float] = {}
    stalled: list[dict[str, Any]] = []
    warming: list[dict[str, Any]] = []
    for t in running:
        if t['hash'] in grace or not is_stalled(t, settings, now_ts):
            continue
        timers[t['hash']] = context['timers'].get(t['hash'], now_ts)
        left = int(timers[t['hash']] + stalled_seconds - now_ts)
        if left <= 0:
            stalled.append(t)
        else:
            warming.append({**t, 'seconds_until_stalled': left})
    stalled.sort(key=lambda t: (timers[t['hash']], t['hash']))
    stalled_hashes = {t['hash'] for t in stalled}

    # Torrents that keep failing wait for their retry time, so they cannot starve the ones behind them.
    held = {h for h, hold in holds.items() if hold.get('reason') == HOLD_START_FAILED and float(hold.get('retry_at') or 0) > now_ts}
    prefer_partial = bool(int(settings.get('prefer_partial_progress', 1) or 0))
    parked_hashes = {t['hash'] for t in parked}
    candidates = sorted((t for t in waiting if t['hash'] not in parked_hashes), key=lambda t: (asked.get(t['hash'], float('inf')), _start_sort_key(t, prefer_partial)))
    ready = [t for t in candidates if t['hash'] not in held]

    def retry_at(t: dict[str, Any]) -> float:
        hold = holds.get(t['hash'])
        return float(hold.get('retry_at') or 0) if hold else now_ts + retry_seconds

    retries = sorted((t for t in parked if retry_seconds and retry_at(t) <= now_ts and t['hash'] not in held), key=lambda t: (retry_at(t), t['hash']))

    over_limit = max(0, len(running) - max_active)
    overflow: list[dict[str, Any]] = []
    replaced: list[dict[str, Any]] = []
    batch = max(1, int(settings.get('stop_batch_size') or 50))
    immediate = bool(int(settings.get('enforce_active_limit_immediately', 1) or 0))
    if mode == MODE_FULL:
        count = over_limit if immediate else min(over_limit, batch)
        overflow = sorted(running, key=lambda t: _overflow_sort_key(t, stalled_hashes))[:count]
        # Stalled torrents only leave when somebody waits for their slot.
        budget = batch if immediate else max(0, batch - len(overflow))
        protect = bool(int(settings.get('protect_active_below_cap', 1) or 0)) and len(running) < max_active
        if not protect:
            overflow_hashes = {t['hash'] for t in overflow}
            free = max(0, max_active - (len(running) - len(overflow)))
            budget = min(budget, max(0, len(ready) - free))
            replaced = [t for t in stalled if t['hash'] not in overflow_hashes][:budget]

    if mode == MODE_SURGE:
        slots = max(1, int(settings.get('surge_refill_batch_size') or 2000))
    else:
        slots = max(0, max_active - (len(running) - len(overflow) - len(replaced)))
    start = ready[:slots]
    retry = retries[:max(0, slots - len(start))]
    started_hashes = {t['hash'] for t in start}
    return {
        'mode': mode,
        'now_ts': now_ts,
        'max_active': max_active,
        'running': running,
        'candidates': candidates,
        'ready': ready,
        'held': [t for t in candidates if t['hash'] in held],
        'parked': parked,
        'timers': timers,
        'stalled': stalled,
        'warming': warming,
        'protected_grace': [t for t in running if t['hash'] in grace],
        'over_limit': over_limit,
        'overflow': overflow,
        'replaced': replaced,
        'slots': slots,
        'start': start,
        'retry': retry,
        'waiting': [t for t in candidates if t['hash'] not in started_hashes],
        'checking': sum(1 for t in managed if not _number(t, 'complete') and _is_checking(t)),
        'excluded': len(excluded),
    }


def _stop_guard(before: dict) -> str:
    if before['checking'] or before['after_check']:
        return 'checking'
    if before['complete']:
        return 'complete'
    if before['paused']:
        return 'paused'
    return '' if before['state'] else 'already_stopped'


def _start_guard(before: dict) -> str:
    if before['checking'] or before['after_check']:
        return 'checking'
    if before['complete']:
        return 'complete'
    if before['missing_data']:
        return 'missing_data'
    return 'already_started' if before['state'] else ''


def _raise_download_cap(client: Any, wanted: int, profile_id: int) -> dict[str, Any]:
    """Raise rTorrent's own download limits when they are lower than the queue limit. 0 means unlimited."""
    keys = ('throttle.max_downloads.global', 'throttle.max_downloads.div')
    result: dict[str, Any] = {'checked': False, 'updated': False, 'items': []}
    raise_keys = []
    for key, value in zip(keys, client.multicall([(key,) for key in keys])):
        if isinstance(value, Fault):
            result['items'].append({'key': key, 'error': value.faultString})
            continue
        current = int(value or 0)
        result['checked'] = True
        result['items'].append({'key': key, 'current': current, 'target': wanted})
        if 0 < current < wanted:
            raise_keys.append((key, current))
    if not raise_keys:
        return result
    for (key, current), value in zip(raise_keys, client.multicall([(f'{key}.set', '', wanted) for key, _current in raise_keys])):
        if isinstance(value, Fault):
            result['items'].append({'key': f'{key}.set', 'error': value.faultString})
        else:
            result.update({'updated': True, 'current': current, 'new': wanted})
    if result['updated']:
        rtorrent.clear_status_meta_cache(profile_id)
    return result


def _batches(items: list[Any], size: int):
    for offset in range(0, len(items), size):
        yield items[offset:offset + size]


def _execute(profile: dict, plan: dict[str, Any]) -> dict[str, Any]:
    """Apply a plan. A connection failure ends the pass, but keeps what was already done."""
    profile_id = int(profile['id'])
    client = rtorrent.client_for(profile)
    outcome: dict[str, Any] = {
        'stopped': [], 'stalled_stopped': [], 'stop_failed': [], 'started': [], 'retried': [], 'start_failed': [],
        'skipped': [], 'labels_failed': [], 'labels_restored': [], 'waiting_labeled': 0, 'rtorrent_cap': {}, 'error': '',
    }

    def stop(torrents: list[dict[str, Any]], label: str) -> None:
        for batch in _batches([t['hash'] for t in torrents], STOP_BATCH_SIZE):
            rtorrent.job_heartbeat()
            for h, item in torrent_state.stop_many(client, batch, guard=_stop_guard, add_label=label).items():
                if item.get('skipped'):
                    outcome['skipped'].append({'hash': h, 'reason': item['skipped']})
                elif item['ok']:
                    outcome['stopped'].append(h)
                    if label == SMART_QUEUE_STALLED_LABEL:
                        outcome['stalled_stopped'].append(h)
                else:
                    outcome['stop_failed'].append({'hash': h, 'error': item.get('error') or 'stop rejected'})

    def start(torrents: list[dict[str, Any]], bucket: str) -> None:
        for batch in _batches([t['hash'] for t in torrents], START_BATCH_SIZE):
            rtorrent.job_heartbeat()
            for h, item in torrent_state.start_many(client, batch, guard=_start_guard).items():
                if item.get('skipped'):
                    outcome['skipped'].append({'hash': h, 'reason': item['skipped']})
                elif item['ok']:
                    outcome['started'].append(h)
                    if bucket == 'retry':
                        outcome['retried'].append(h)
                else:
                    outcome['start_failed'].append({'hash': h, 'error': item.get('error') or 'start rejected'})

    try:
        wanted_cap = plan['max_active'] if plan['mode'] != MODE_SURGE else len(plan['running']) + len(plan['start']) + len(plan['retry'])
        if plan['start'] or plan['retry']:
            outcome['rtorrent_cap'] = _raise_download_cap(client, max(plan['max_active'], wanted_cap), profile_id)
        stop(plan['overflow'], SMART_QUEUE_LABEL)
        stop(plan['replaced'], SMART_QUEUE_STALLED_LABEL)
        # Start only into slots that are really free: a failed stop still occupies its slot.
        missing_slots = len(outcome['stop_failed']) if plan['mode'] == MODE_FULL else 0
        queue = [('start', t) for t in plan['start']] + [('retry', t) for t in plan['retry']]
        queue = queue[:max(0, len(queue) - missing_slots)] if missing_slots else queue
        start([t for kind, t in queue if kind == 'start'], 'start')
        start([t for kind, t in queue if kind == 'retry'], 'retry')

        changes: dict[str, tuple[set, set]] = {}
        for t in plan['waiting']:
            if not _has_label(t, SMART_QUEUE_LABEL) and not _has_label(t, SMART_QUEUE_STALLED_LABEL):
                changes[t['hash']] = ({SMART_QUEUE_LABEL}, set())
        changes.update(_leftover_labels(plan))
        changed, failed = torrent_state.edit_labels(client, changes)
        outcome['labels_failed'] = failed
        outcome['waiting_labeled'] = sum(1 for h in changed if changes[h][0])
        outcome['labels_restored'] = [h for h in changed if changes[h][1]]
    except Exception as exc:
        if not rtorrent.is_rtorrent_unavailable_error(exc):
            raise
        outcome['error'] = rtorrent.rtorrent_error_message(exc)
    return outcome


def _leftover_labels(plan: dict[str, Any]) -> dict[str, tuple[set, set]]:
    """Find technical labels on torrents that no longer wait, for example after a start in another client."""
    stopping = {t['hash'] for t in plan['overflow'] + plan['replaced']}
    changes: dict[str, tuple[set, set]] = {}
    for t in plan['running']:
        if t['hash'] in stopping:
            continue
        remove = {SMART_QUEUE_LABEL} if _has_label(t, SMART_QUEUE_LABEL) else set()
        if _has_label(t, SMART_QUEUE_STALLED_LABEL) and t['hash'] not in plan['timers']:
            remove.add(SMART_QUEUE_STALLED_LABEL)
        if remove:
            changes[t['hash']] = (set(), remove)
    for t in plan.get('finished') or []:
        changes[t['hash']] = (set(), {SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL})
    return changes


def _finished_with_labels(torrents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [t for t in torrents if _number(t, 'complete') and (_has_label(t, SMART_QUEUE_LABEL) or _has_label(t, SMART_QUEUE_STALLED_LABEL))]


def _store_timers(profile_id: int, settings: dict[str, Any], plan: dict[str, Any], stopped: set[str]) -> None:
    """Persist stalled timers; only timers that still count are kept."""
    timer_key, now = stalled_timer_key(settings), utcnow()
    with connect() as conn:
        conn.execute('DELETE FROM smart_queue_stalled WHERE profile_id=?', (profile_id,))
        conn.executemany(
            'INSERT INTO smart_queue_stalled(profile_id,torrent_hash,first_stalled_at,updated_at,timer_key) VALUES(?,?,?,?,?)',
            [(profile_id, h, datetime.fromtimestamp(first, timezone.utc).isoformat(timespec='seconds'), now, timer_key) for h, first in plan['timers'].items() if h not in stopped],
        )


def _store_outcome(profile_id: int, settings: dict[str, Any], torrents: list[dict[str, Any]], plan: dict[str, Any], holds: dict[str, dict], outcome: dict[str, Any]) -> None:
    """Remember fresh starts, and when stalled or failing torrents may be tried again."""
    now_ts, now = time.time(), utcnow()
    retry_seconds = max(0, int(settings.get('stalled_retry_minutes') or 0)) * 60
    grace = max(0, int(settings.get('start_grace_seconds') or 0))
    known = {t['hash'] for t in torrents}
    finished = {t['hash'] for t in torrents if _number(t, 'complete')}
    parked = {t['hash'] for t in plan['parked']}
    running = {t['hash'] for t in plan['running']}
    rows: list[tuple] = []
    for item in outcome['start_failed']:
        previous = holds.get(item['hash'])
        attempts = int(previous.get('attempts') or 0) + 1 if previous and previous.get('reason') == HOLD_START_FAILED else 1
        delay = min(START_BACKOFF_MAX_SECONDS, START_BACKOFF_SECONDS * 2 ** min(10, attempts - 1))
        rows.append((profile_id, item['hash'], HOLD_START_FAILED, attempts, now_ts + delay, str(item['error'])[:500], now))
    for h in outcome['stalled_stopped']:
        rows.append((profile_id, h, HOLD_STALLED, 1, now_ts + retry_seconds, '', now))
    # Torrents parked by an older version, or labelled by hand, start waiting now.
    for h in parked - set(holds) - set(outcome['started']):
        rows.append((profile_id, h, HOLD_STALLED, 1, now_ts + retry_seconds, '', now))
    gone = {
        h for h, hold in holds.items()
        if h not in known or h in finished or h in outcome['started'] or (hold.get('reason') == HOLD_STALLED and h not in parked)
        or (hold.get('reason') == HOLD_START_NEXT and h in running)
    }
    with connect() as conn:
        conn.executemany('DELETE FROM smart_queue_holds WHERE profile_id=? AND torrent_hash=?', [(profile_id, h) for h in gone])
        conn.executemany(
            'INSERT OR REPLACE INTO smart_queue_holds(profile_id,torrent_hash,reason,attempts,retry_at,message,updated_at) VALUES(?,?,?,?,?,?,?)', rows)
        expired = datetime.fromtimestamp(now_ts - grace, timezone.utc).isoformat(timespec='seconds')
        conn.execute('DELETE FROM smart_queue_start_grace WHERE profile_id=? AND started_at<=?', (profile_id, expired))
        conn.executemany(
            'INSERT OR REPLACE INTO smart_queue_start_grace(profile_id,torrent_hash,started_at,updated_at) VALUES(?,?,?,?)',
            [(profile_id, h, now, now) for h in outcome['started']],
        )


_MODE_NAMES = {MODE_FULL: 'Smart Queue', MODE_REFILL: 'Cooldown refill', MODE_SURGE: 'Surge refill'}


def _decision_text(plan: dict[str, Any], outcome: dict[str, Any]) -> str:
    """One sentence that explains the pass, also when nothing happened."""
    parts = []
    if outcome['stopped']:
        parts.append(f"stopped {len(outcome['stopped'])}")
    if outcome['started']:
        parts.append(f"started {len(outcome['started'])}")
    if outcome['start_failed'] or outcome['stop_failed']:
        parts.append(f"failed {len(outcome['start_failed']) + len(outcome['stop_failed'])}")
    if outcome['error']:
        parts.append(f"interrupted: {outcome['error']}")
    if not parts:
        if not plan['slots']:
            parts.append(f"nothing to do, all slots are used ({len(plan['running'])}/{plan['max_active']})")
        elif plan['held'] and not plan['ready']:
            parts.append('nothing to start, all waiting torrents failed recently and will be retried later')
        else:
            parts.append('nothing to do, no torrent is waiting')
    if plan['stalled']:
        protected = len(plan['stalled']) - len(outcome['stalled_stopped'])
        parts.append(f"stalled {len(plan['stalled'])}" + (f" ({protected} kept)" if protected else ''))
    return f"{_MODE_NAMES[plan['mode']]}: {', '.join(parts)}"


def _summary(settings: dict[str, Any], torrents: list[dict[str, Any]], plan: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
    mode = plan['mode']
    active_after_stop = max(0, len(plan['running']) - len(outcome['stopped']))
    return {
        'decision': _decision_text(plan, outcome),
        'mode': mode,
        'cooldown_refill': mode == MODE_REFILL,
        'surge_refill': mode == MODE_SURGE,
        'checked': len(torrents),
        'max_active_downloads': plan['max_active'],
        'active_before': len(plan['running']),
        'active_after_stop': active_after_stop,
        'active_after_expected': active_after_stop + len(outcome['started']),
        'active_transferring_count': sum(1 for t in plan['running'] if _number(t, 'down_rate') or _number(t, 'up_rate')),
        'available_slots': plan['slots'],
        'candidates': len(plan['candidates']),
        'held_after_failure': len(plan['held']),
        'over_limit': plan['over_limit'],
        'stopped': outcome['stopped'],
        'started': outcome['started'],
        'retried': outcome['retried'],
        'stop_failed': outcome['stop_failed'],
        'start_failed': outcome['start_failed'],
        'skipped': outcome['skipped'],
        'stalled_detected': len(plan['stalled']),
        'stalled_stopped': len(outcome['stalled_stopped']),
        'stalled_labeled': outcome['stalled_stopped'],
        'protected_stalled': max(0, len(plan['stalled']) - len(outcome['stalled_stopped'])),
        'stalled_parked': len(plan['parked']),
        'start_grace_protected': len(plan['protected_grace']),
        'checking': plan['checking'],
        'waiting_labeled': len(plan['waiting']),
        'labels_restored': outcome['labels_restored'],
        'labels_failed': outcome['labels_failed'],
        'excluded': plan['excluded'],
        'rtorrent_cap': outcome['rtorrent_cap'],
        'error': outcome['error'],
    }


def _due_mode(settings: dict[str, Any], force: bool) -> str:
    """Return which pass is due now, or '' when Smart Queue has to wait."""
    if force:
        return MODE_FULL
    if int(settings.get('surge_refill_enabled') or 0) and not surge_refill_remaining(settings):
        return MODE_SURGE
    if not cooldown_remaining(settings):
        return MODE_FULL
    if int(settings.get('refill_enabled') or 0) and not refill_remaining(settings):
        return MODE_REFILL
    return ''


def _should_disable_when_idle(settings: dict[str, Any], torrents: list[dict[str, Any]], plan: dict[str, Any]) -> bool:
    # An empty list is more likely rTorrent loading its session than a finished queue.
    return bool(int(settings.get('auto_stop_idle') or 0) and torrents and not plan['running'] and not plan['candidates']
                and not plan['parked'] and not plan['checking'])


def _disable_when_idle(profile_id: int, torrents: list[dict[str, Any]], plan: dict[str, Any]) -> dict[str, Any]:
    with connect() as conn:
        conn.execute('UPDATE smart_queue_settings SET enabled=0, last_run_at=?, updated_at=? WHERE profile_id=?', (utcnow(), utcnow(), profile_id))
    message = 'Smart Queue was switched off, because no download is active or waiting.'
    add_history(profile_id, 'auto_stopped_idle', [], [], len(torrents), {
        'decision': message, 'enabled': False, 'checked': len(torrents), 'active_before': 0, 'max_active_downloads': plan['max_active'],
    })
    return {'ok': True, 'enabled': False, 'auto_stopped_idle': True, 'stopped': [], 'started': [], 'checked': len(torrents),
            'settings': get_settings(profile_id), 'message': message}


def _check_disabled(profile: dict, cleanup: bool, snapshot: list[dict[str, Any]] | None) -> dict[str, Any]:
    profile_id = int(profile['id'])
    restored: list[str] = []
    if cleanup:
        labelled = [t for t in load_torrents(profile, snapshot) if _has_label(t, SMART_QUEUE_LABEL)]
        if labelled:
            restored, _failed = torrent_state.edit_labels(rtorrent.client_for(profile), {t['hash']: (set(), {SMART_QUEUE_LABEL}) for t in labelled})
    _record_disabled_waiting_once(profile_id, 0, {'labels_restored': restored})
    return {'ok': True, 'enabled': False, 'stopped': [], 'started': [], 'labels_restored': restored, 'message': 'Smart Queue disabled, waiting for start'}


def start_next(profile_id: int, hashes: list[str], wanted: bool = True) -> dict[str, Any]:
    """Put waiting torrents at the front of the queue, or back in their normal place."""
    wanted_hashes = list(dict.fromkeys(hashes))
    if not wanted:
        with connect() as conn:
            conn.executemany('DELETE FROM smart_queue_holds WHERE profile_id=? AND torrent_hash=? AND reason=?', [(profile_id, h, HOLD_START_NEXT) for h in wanted_hashes])
        return {'changed': wanted_hashes, 'skipped': []}
    from .torrent_cache import torrent_cache

    excluded = _excluded_hashes(profile_id)
    waiting = {t['hash'] for t in torrent_cache.snapshot(profile_id) if t.get('hash') and t['hash'] not in excluded and is_waiting_download(t)}
    changed = [h for h in wanted_hashes if h in waiting]
    now_ts, now = time.time(), utcnow()
    with connect() as conn:
        conn.executemany(
            'INSERT OR REPLACE INTO smart_queue_holds(profile_id,torrent_hash,reason,attempts,retry_at,message,updated_at) VALUES(?,?,?,?,?,?,?)',
            # The small step keeps the order in which the torrents were given.
            [(profile_id, h, HOLD_START_NEXT, 0, now_ts + index / 1000, '', now) for index, h in enumerate(changed)],
        )
    return {'changed': changed, 'skipped': [h for h in wanted_hashes if h not in waiting]}


def queue_status(profile_id: int) -> dict[str, Any]:
    """Explain the queue as it is now: who uses the slots, who is next, and why the others wait.

    It uses the poller snapshot and the same plan as a real pass, so it never asks rTorrent for anything.
    """
    from . import download_planner
    from .torrent_cache import torrent_cache

    now_ts = time.time()
    settings = get_settings(profile_id)
    context = load_context(profile_id, settings, now_ts)
    plan = build_plan(settings, torrent_cache.snapshot(profile_id), context, now_ts=now_ts)
    holds = context['holds']
    hashes = {key: {t['hash'] for t in plan[key]} for key in ('overflow', 'replaced', 'stalled')}
    warming = {t['hash']: t['seconds_until_stalled'] for t in plan['warming']}

    def row(t: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {**{key: t.get(key) for key in ('hash', 'name', 'progress', 'size', 'down_rate', 'seeds', 'peers', 'priority')}, **extra}

    def running_row(t: dict[str, Any]) -> dict[str, Any]:
        h = t['hash']
        if h in hashes['overflow']:
            return row(t, why='over_limit')
        if h in hashes['replaced']:
            return row(t, why='stalled_replaced')
        if h in hashes['stalled']:
            return row(t, why='stalled_kept')
        if h in warming:
            return row(t, why='no_progress', seconds=warming[h])
        return row(t, why='fresh' if h in context['grace'] and not _number(t, 'down_rate') else 'downloading')

    def hold_row(t: dict[str, Any]) -> dict[str, Any]:
        hold = holds.get(t['hash']) or {}
        return row(t, seconds=max(0, int(float(hold.get('retry_at') or 0) - now_ts)) if hold else None, message=hold.get('message') or t.get('message') or '')

    running = sorted(plan['running'], key=lambda t: (-_number(t, 'down_rate'), -progress_value(t), t['hash']))
    parked = sorted(plan['parked'], key=lambda t: (float((holds.get(t['hash']) or {}).get('retry_at') or 2**62), t['hash']))
    return {
        'loaded': torrent_cache.age_seconds(profile_id) is not None,
        'enabled': bool(int(settings.get('enabled') or 0)),
        'planner_reasons': download_planner.downloads_blocked(profile_id),
        'max_active': plan['max_active'],
        'counts': {'running': len(running), 'next': len(plan['ready']), 'failed': len(plan['held']), 'stalled': len(parked),
                   'checking': plan['checking'], 'excluded': plan['excluded']},
        'stalled_retry': bool(int(settings.get('stalled_retry_minutes') or 0)),
        'running': [running_row(t) for t in running[:STATUS_LIST_LIMIT]],
        'next': [row(t, asked=(holds.get(t['hash']) or {}).get('reason') == HOLD_START_NEXT) for t in plan['ready'][:STATUS_LIST_LIMIT]],
        'failed': [hold_row(t) for t in plan['held'][:STATUS_LIST_LIMIT]],
        'stalled': [hold_row(t) for t in parked[:STATUS_LIST_LIMIT]],
        **_timing(settings),
    }


def dry_run(profile: dict | None = None, user_id: int | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the plan for the current torrents and unsaved settings without changing anything."""
    from . import smart_queue_simulation

    return smart_queue_simulation.dry_run(profile=profile, user_id=user_id, data=data)


def check(profile: dict | None = None, user_id: int | None = None, force: bool = False, cleanup_disabled: bool = True, torrents_snapshot: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Run the pass that is due. ``force`` is the manual check and ignores cooldowns and the enabled switch."""
    profile = profile or active_profile()
    if not profile:
        return {'ok': False, 'error': 'No active rTorrent profile'}
    profile_id = int(profile['id'])
    lock = _profile_lock(profile_id)
    if not lock.acquire(timeout=MANUAL_CHECK_LOCK_TIMEOUT if force else 0):
        message = 'Another Smart Queue check is still running'
        return {'ok': not force, 'enabled': True, 'busy': True, 'stopped': [], 'started': [], **({'error': message} if force else {'message': message})}
    try:
        return _check_locked(profile, user_id or default_user_id(), force, cleanup_disabled, torrents_snapshot)
    finally:
        lock.release()


def _check_locked(profile: dict, user_id: int, force: bool, cleanup_disabled: bool, snapshot: list[dict[str, Any]] | None) -> dict[str, Any]:
    from . import download_planner

    profile_id = int(profile['id'])
    settings = get_settings(profile_id)
    enabled = bool(int(settings.get('enabled') or 0))
    if not enabled and not force:
        return _check_disabled(profile, cleanup_disabled, snapshot)
    idle = {'ok': True, 'enabled': enabled, 'stopped': [], 'started': [], 'settings': settings}
    mode = _due_mode(settings, force)
    if not mode:
        return {**idle, 'cooldown_skipped': True, **_timing(settings)}
    blocked = download_planner.downloads_blocked(profile_id)
    if blocked:
        # The schedule wins: starting torrents now would undo the pause a moment after it was made.
        return {**idle, 'planner_paused': True, 'planner_reasons': blocked, **_timing(settings),
                'message': f"Download Planner has paused downloads ({', '.join(blocked)}); Smart Queue waits."}

    torrents = load_torrents(profile, snapshot)
    context = load_context(profile_id, settings, time.time())
    plan = build_plan(settings, torrents, context, mode=mode)
    plan['finished'] = _finished_with_labels(torrents)
    if enabled and _should_disable_when_idle(settings, torrents, plan):
        return _disable_when_idle(profile_id, torrents, plan)

    outcome = _execute(profile, plan)
    _store_timers(profile_id, settings, plan, set(outcome['stopped']))
    _store_outcome(profile_id, settings, torrents, plan, context['holds'], outcome)
    if not outcome['error'] or outcome['stopped'] or outcome['started']:
        _mark_mode_run(profile_id, mode)
        if mode != MODE_FULL:
            _mark_mode_run(profile_id, MODE_REFILL)
    details = {**_summary(settings, torrents, plan, outcome), 'enabled': enabled}
    changed = bool(outcome['stopped'] or outcome['started'] or outcome['stop_failed'] or outcome['start_failed'] or outcome['error'])
    # A refill runs every few minutes; an empty one is not worth a history row.
    if changed or mode != MODE_REFILL:
        event = 'manual_check' if force else {MODE_FULL: 'auto_check', MODE_REFILL: 'cooldown_refill', MODE_SURGE: 'surge_refill'}[mode]
        add_history(profile_id, event, outcome['stopped'], outcome['started'], len(torrents), details, user_id)
    _diagnostics_write(f'smart_queue.{mode}', {'profile_id': profile_id, 'force': force, **details}, {
        'settings': settings,
        **{key: [{k: t.get(k) for k in ('hash', 'name', 'status', 'progress', 'label', 'seeds', 'peers', 'down_rate')} for t in plan[key]]
           for key in ('overflow', 'replaced', 'start', 'retry', 'waiting', 'held', 'stalled')},
    })
    settings = get_settings(profile_id)
    return {**details, 'ok': not outcome['error'], 'settings': settings, **_timing(settings), 'history_total': count_history(profile_id)}
