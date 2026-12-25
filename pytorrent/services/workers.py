"""Durable job queue.

Rows in the ``jobs`` table are the queue. One scheduler thread decides which pending
job may start; a job gets its thread only after that, so waiting jobs block nothing.

A pending job starts when all of these are true:

* its lane (urgent, light or heavy) has a free slot for the profile,
* ordered jobs before it leave a free ordered slot in every profile it touches,
* no running or earlier pending job works on one of its torrents.
"""
from __future__ import annotations
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from . import rtorrent, auth, disk_guard, operation_logs, user_paths
from .preferences import get_profile, get_profile_for_system
from ..config import WORKERS
from ..db import connect, utcnow, default_user_id
from .torrent_cache import torrent_cache
from .torrent_summary import cached_summary

LOGGER = logging.getLogger(__name__)

LIGHT_ACTIONS = {"start", "stop", "pause", "resume", "unpause", "set_label", "edit_labels", "set_ratio_group", "reannounce", "set_limits"}
PRIORITY_ACTIONS = {"add_torrent_raw"}
HASH_REQUIRED_ACTIONS = {"start", "stop", "pause", "resume", "unpause", "recheck", "recreate_files", "reannounce", "remove", "move", "profile_transfer", "set_label", "edit_labels", "set_ratio_group"}
SCHEDULER_INTERVAL_SECONDS = 5.0
HEARTBEAT_INTERVAL_SECONDS = 15.0
# A job of a process that ended without cleaning up is taken over after this time without a heartbeat.
ORPHAN_AFTER_SECONDS = 45.0
URGENT_JOBS_PER_PROFILE = 4
# rTorrent being unavailable is not a failure of the job, so such attempts are not counted.
UNAVAILABLE_RETRY_DELAYS = (5, 15, 30, 60, 120, 300, 600, 900, 900, 900)
FAILED_RETRY_DELAY_SECONDS = 5.0

_socketio = None
_watchdog_started = False
_watchdog_lock = threading.Lock()
_disk_refresh_delays = (30, 90)
_disk_refresh_min_immediate_seconds = 5
_disk_refresh_lock = threading.Lock()
_disk_refresh_timers: dict[tuple[int, int], threading.Timer] = {}
_disk_refresh_last_immediate: dict[int, float] = {}


@dataclass
class _Runner:
    """A job that owns a thread in this process."""
    job_id: str
    lane: str
    profile_ids: set[int]
    ordered: bool
    hashes: set[str]
    beat_at: float = field(default_factory=time.monotonic)
    saved_at: float = field(default_factory=time.monotonic)


class JobStopped(RuntimeError):
    """The job is no longer marked as running, so its thread must not change anything more."""


_scheduler_lock = threading.Lock()
_wake_scheduler = threading.Event()
_runners: dict[str, _Runner] = {}
_retry_at: dict[str, float] = {}
_unavailable_attempts: dict[str, int] = {}
# job id -> (SCGI address, time of the failure) of jobs that wait for rTorrent to answer again
_waiting_for_rtorrent: dict[str, tuple[str, float]] = {}


def set_socketio(socketio):
    global _socketio
    _socketio = socketio


def _emit(name: str, payload: dict):
    if not _socketio:
        return
    try:
        profile_id = payload.get("profile_id")
        if profile_id:
            _socketio.emit(name, payload, to=f"profile:{int(profile_id)}")
        else:
            _socketio.emit(name, payload)
    except Exception:
        # Socket notifications are observational only; a transient websocket
        # failure must never change a durable job state or fail an API action.
        return


def _record_job_event(*args, **kwargs) -> None:
    try:
        operation_logs.record_job_event(*args, **kwargs)
    except Exception:
        # Operation logs must not become a second failure after the real
        # mutation has already committed.
        return


def _record_worker_event(*args, **kwargs) -> None:
    try:
        operation_logs.record_worker_event(*args, **kwargs)
    except Exception:
        return


def _job_actor_type(job: dict) -> str:
    """Return the durable execution identity for audit output."""
    # Note: system_managed is stored outside user payloads and is the only source of system execution trust.
    return "system" if bool(int((job or {}).get("system_managed") or 0)) else "user"


def _bounded_int(value, default: int, minimum: int = 1) -> int:
    try:
        parsed = int(value if value is not None else default)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, parsed)


def _is_light_action(action_name: str) -> bool:
    return str(action_name or "") in LIGHT_ACTIONS


def _profile_heavy_limit(profile: dict) -> int:
    return _bounded_int(profile.get("max_parallel_jobs"), 5)


def _profile_light_limit(profile: dict) -> int:
    return _bounded_int(profile.get("light_parallel_jobs"), 4)


def _profile_ordered_limit(profile: dict) -> int:
    # Note: Ordered heavy jobs stay sequential by default but can be explicitly allowed to overlap per profile.
    return _bounded_int(profile.get("ordered_parallel_jobs"), 1)


def _job_row(job_id: str):
    with connect() as conn:
        return conn.execute("SELECT rowid AS _rowid, * FROM jobs WHERE id=?", (job_id,)).fetchone()


def _profile_for_job(job: dict, profile_id: int | None = None):
    """Resolve a job profile with either user or trusted scheduler authority."""
    # Note: Only the durable database flag can bypass user visibility; payload fields are never trusted for authorization.
    resolved_profile_id = int(job.get("profile_id") or 0) if profile_id is None else int(profile_id or 0)
    if not resolved_profile_id:
        return None
    if bool(int(job.get("system_managed") or 0)):
        return get_profile_for_system(resolved_profile_id)
    user_id = int(job.get("user_id") or 0)
    # Note: User mutations are reauthorized at execution time so a queued job cannot outlive revoked RW permission.
    if not auth.can_write_profile(resolved_profile_id, user_id):
        return None
    return get_profile(resolved_profile_id, user_id)


def _job_payload(row) -> dict:
    try:
        return json.loads((row or {}).get("payload_json") or "{}")
    except Exception:
        return {}


def _is_ordered_job(row) -> bool:
    payload = _job_payload(row)
    action = str((row or {}).get("action") or "")
    return action in {"move", "remove", "profile_transfer", "add_magnet", "add_torrent_raw"} or bool(payload.get("requires_order"))


def _is_priority_job(row) -> bool:
    # Note: Uploaded torrent files are treated as top-priority jobs so they can enter rTorrent before regular queued work.
    payload = _job_payload(row)
    action = str((row or {}).get("action") or "")
    return bool(payload.get("priority_job") or payload.get("force_job")) or action in PRIORITY_ACTIONS or action == "set_limits"


def _is_light_job(row) -> bool:
    return _is_light_action(str((row or {}).get("action") or ""))


def _ordered_profile_ids(row) -> set[int]:
    """Return every profile touched by an ordered job."""
    # Note: Profile-transfer jobs touch both source and target profiles, so they must be ordered across both sides.
    ids: set[int] = set()
    try:
        profile_id = int((row or {}).get("profile_id") or 0)
        if profile_id:
            ids.add(profile_id)
    except Exception:
        pass
    try:
        payload = _job_payload(row)
        target_id = int(payload.get("target_profile_id") or 0)
        if str((row or {}).get("action") or "") == "profile_transfer" and target_id:
            ids.add(target_id)
    except Exception:
        pass
    return ids


def _ordered_profile_limits(profile_ids: set[int]) -> dict[int, int]:
    # Note: Cross-profile jobs must respect the ordered-job limit of every profile they touch.
    if not profile_ids:
        return {}
    placeholders = ",".join("?" for _ in profile_ids)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT id, ordered_parallel_jobs FROM rtorrent_profiles WHERE id IN ({placeholders})",
            tuple(sorted(profile_ids)),
        ).fetchall()
    limits = {int(row["id"]): _profile_ordered_limit(row) for row in rows}
    return {profile_id: limits.get(profile_id, 1) for profile_id in profile_ids}


def _has_ordered_blocker_rows(profile_ids: set[int], rows) -> bool:
    for row in rows:
        if not _is_ordered_job(row) or _is_priority_job(row):
            continue
        if profile_ids.intersection(_ordered_profile_ids(row)):
            return True
    return False


def _has_active_ordered_blockers(profile_ids: set[int]) -> bool:
    if not profile_ids:
        return False
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT rowid AS _rowid, profile_id, action, payload_json
            FROM jobs
            WHERE status IN ('pending', 'running')
            ORDER BY rowid
            """
        ).fetchall()
    return _has_ordered_blocker_rows(profile_ids, rows)


def _prepare_enqueue_payload(action_name: str, profile_id: int, payload: dict, force: bool) -> dict:
    payload = dict(payload or {})
    if action_name in PRIORITY_ACTIONS:
        # Note: Raw torrent uploads use priority scheduling, but they are marked as forced only when they bypass real ordered blockers.
        payload["priority_job"] = True
        if _has_active_ordered_blockers({int(profile_id)}):
            payload["force_job"] = True
            payload["force_reason"] = "ordered_queue_blocker"
    if force:
        payload["force_job"] = True
        payload["priority_job"] = True
        payload["force_reason"] = payload.get("force_reason") or "manual"
    return payload


def _set_job(job_id: str, status: str, error: str = "", result: dict | None = None, started: bool = False, finished: bool = False) -> bool:
    now = utcnow()
    fields = ["status=?", "error=?", "updated_at=?"]
    values: list = [status, error, now]
    if result is not None:
        fields.append("result_json=?")
        values.append(json.dumps(result))
    if started:
        fields.append("started_at=?")
        values.append(now)
    if finished:
        fields.append("finished_at=?")
        values.append(now)
    values.append(job_id)
    with connect() as conn:
        # The outcome of a job that was already ended by the watchdog must not be rewritten.
        cur = conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id=? AND status IN ('pending','running')", values)
        return int(cur.rowcount or 0) == 1


def _job_state(row) -> dict:
    try:
        return json.loads((row or {}).get("state_json") or "{}")
    except Exception:
        return {}


def _checkpoint_job(job_id: str, state: dict, progress_current: int | None = None, progress_total: int | None = None) -> None:
    now = utcnow()
    fields = ["state_json=?", "heartbeat_at=?", "updated_at=?"]
    values: list = [json.dumps(state), now, now]
    if progress_current is not None:
        fields.append("progress_current=?")
        values.append(int(progress_current))
    if progress_total is not None:
        fields.append("progress_total=?")
        values.append(int(progress_total))
    values.append(job_id)
    _beat(job_id)
    with connect() as conn:
        cur = conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id=? AND status='running'", values)
    if int(cur.rowcount or 0) != 1:
        raise JobStopped("The job was ended by the watchdog")


def _beat(job_id: str) -> None:
    """Note progress of a running job; the scheduler writes it to the database from time to time."""
    runner = _runners.get(job_id)
    if runner:
        runner.beat_at = time.monotonic()


def _job_lane(row, payload: dict) -> str:
    action = str(row["action"] or "")
    if payload.get("priority_job") or payload.get("force_job") or action in PRIORITY_ACTIONS or action == "set_limits":
        return "urgent"
    return "light" if action in LIGHT_ACTIONS else "heavy"


def _payload_hashes(payload: dict) -> set[str]:
    return {str(h).upper() for h in payload.get("hashes") or [] if h}


def _startable_jobs(rows: list[dict], runners: list[_Runner], limits: dict[int, dict[str, int]], retry_at: dict[str, float], now: float) -> list[tuple[dict, _Runner]]:
    """Choose the pending jobs that may start now. ``rows`` are ordered from the oldest one."""
    busy: dict[int, set[str]] = {}
    used: dict[tuple[int, str], int] = {}
    ordered: dict[int, int] = {}

    def occupy(runner: _Runner, *, started: bool) -> None:
        for profile_id in runner.profile_ids:
            busy.setdefault(profile_id, set()).update(runner.hashes)
            if started:
                used[(profile_id, runner.lane)] = used.get((profile_id, runner.lane), 0) + 1
            if runner.ordered:
                ordered[profile_id] = ordered.get(profile_id, 0) + 1

    for runner in runners:
        occupy(runner, started=True)
    running_hashes = {profile_id: set(hashes) for profile_id, hashes in busy.items()}
    active = {runner.job_id for runner in runners}
    startable = []
    for row in rows:
        if row["id"] in active:
            continue
        payload = _job_payload(row)
        lane = _job_lane(row, payload)
        profile_ids = _ordered_profile_ids(row)
        forced = bool(payload.get("force_job"))
        candidate = _Runner(row["id"], lane, profile_ids, _is_ordered_job(row) and lane != "urgent", _payload_hashes(payload))
        # A forced job may overtake waiting jobs, but never touch a torrent that is being processed.
        taken = running_hashes if forced else busy
        free = (
            retry_at.get(row["id"], 0.0) <= now
            and all(used.get((pid, lane), 0) < limits.get(pid, {}).get(lane, 1) for pid in profile_ids)
            and not (candidate.ordered and any(ordered.get(pid, 0) >= limits.get(pid, {}).get("ordered", 1) for pid in profile_ids))
            and not any(taken.get(pid, set()) & candidate.hashes for pid in profile_ids)
        )
        occupy(candidate, started=free)
        if free:
            for profile_id in profile_ids:
                running_hashes.setdefault(profile_id, set()).update(candidate.hashes)
            startable.append((row, candidate))
    return startable


def _profile_limits() -> dict[int, dict[str, int]]:
    with connect() as conn:
        rows = conn.execute("SELECT id, max_parallel_jobs, light_parallel_jobs, ordered_parallel_jobs FROM rtorrent_profiles").fetchall()
    return {
        int(row["id"]): {
            "heavy": min(WORKERS, _profile_heavy_limit(row)), "light": min(16, _profile_light_limit(row)),
            "ordered": _profile_ordered_limit(row), "urgent": URGENT_JOBS_PER_PROFILE,
        }
        for row in rows
    }


def _release_waiting_jobs() -> None:
    """End the delay of jobs whose rTorrent answers again, e.g. after a long start or session save."""
    for job_id, (url, failed_at) in list(_waiting_for_rtorrent.items()):
        health = rtorrent.endpoint_health(url)
        if not health.get("consecutive_failures") and float(health.get("last_success_at") or 0) >= failed_at + UNAVAILABLE_RETRY_DELAYS[0]:
            _waiting_for_rtorrent.pop(job_id, None)
            _retry_at.pop(job_id, None)


def _start_ready_jobs() -> int:
    """Claim and start everything that may run now."""
    with _scheduler_lock:
        with connect() as conn:
            rows = conn.execute(
                "SELECT rowid AS _rowid, id, user_id, profile_id, action, payload_json FROM jobs WHERE status='pending' ORDER BY rowid LIMIT 2000"
            ).fetchall()
        known = {row["id"] for row in rows} | set(_runners)
        for registry in (_retry_at, _unavailable_attempts, _waiting_for_rtorrent):
            for job_id in [job_id for job_id in registry if job_id not in known]:
                registry.pop(job_id, None)
        if not rows:
            return 0
        _release_waiting_jobs()
        chosen = _startable_jobs(rows, list(_runners.values()), _profile_limits(), _retry_at, time.monotonic())
        for row, runner in chosen:
            _runners[runner.job_id] = runner
    for _row, runner in chosen:
        try:
            threading.Thread(target=_run, args=(runner,), name=f"pytorrent-job-{runner.lane}", daemon=True).start()
        except RuntimeError:
            # No thread available now; the job stays pending and is tried again with the next pass.
            _runners.pop(runner.job_id, None)
    return len(chosen)


def _submit_job(job_id: str, action_name: str | None = None) -> None:
    """Tell the scheduler that a job may be ready."""
    _wake_scheduler.set()


def prepare_jobs(specs: list[dict]) -> list[dict]:
    """Normalize job rows before any database write so batches can be inserted atomically."""
    # Note: system_managed is accepted only from internal call specifications and is persisted outside user-controlled payload JSON.
    prepared: list[dict] = []
    checked_paths: set = set()
    for spec in specs or []:
        action_name = str(spec.get("action_name") or spec.get("action") or "").strip()
        if not action_name:
            raise ValueError("Job action is required")
        profile_id = int(spec.get("profile_id") or 0)
        if not profile_id:
            raise ValueError("Job profile is required")
        user_id = int(spec.get("user_id") or auth.current_user_id() or default_user_id())
        max_attempts = max(1, int(spec.get("max_attempts") or 2))
        force = bool(spec.get("force"))
        payload = _prepare_enqueue_payload(action_name, profile_id, dict(spec.get("payload") or {}), force)
        if not spec.get("system_managed"):
            try:
                user_paths.require_allowed_for_job(profile_id, action_name, payload, user_id, checked_paths)
            except rtorrent.RtorrentUnavailableError:
                # The job checks it again when it starts.
                pass
        # Note: Hash-based mutations are invalid without at least one torrent, independent of frontend selection guards.
        if action_name in HASH_REQUIRED_ACTIONS and not [h for h in (payload.get("hashes") or []) if str(h or "").strip()]:
            raise ValueError("At least one torrent hash is required")
        now = utcnow()
        prepared.append({
            "job_id": uuid.uuid4().hex,
            "user_id": user_id,
            "profile_id": profile_id,
            "system_managed": 1 if spec.get("system_managed") else 0,
            "action_name": action_name,
            "payload": payload,
            "max_attempts": max_attempts,
            "progress_total": len(payload.get("hashes") or []),
            "created_at": now,
        })
    return prepared


def insert_prepared_jobs(conn, prepared: list[dict]) -> None:
    # Note: The durable system flag lets watchdog retries preserve the original scheduler execution scope.
    for job in prepared:
        conn.execute(
            "INSERT INTO jobs(id,user_id,profile_id,system_managed,action,payload_json,status,attempts,max_attempts,progress_total,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job["job_id"], job["user_id"], job["profile_id"], job["system_managed"], job["action_name"],
                json.dumps(job["payload"]), "pending", 0, job["max_attempts"], job["progress_total"],
                job["created_at"], job["created_at"],
            ),
        )


def dispatch_prepared_jobs(prepared: list[dict]) -> None:
    """Best-effort post-commit dispatch. A committed pending row stays recoverable by the watchdog."""
    for job in prepared:
        _record_job_event(
            job["profile_id"], job["action_name"], "queued", job["payload"],
            job_id=job["job_id"], user_id=job["user_id"],
            actor_type="system" if int(job.get("system_managed") or 0) else "user",
        )
        try:
            _emit("job_update", {
                "id": job["job_id"], "action": job["action_name"],
                "profile_id": job["profile_id"], "status": "pending",
            })
        except Exception:
            pass
        try:
            _submit_job(job["job_id"], job["action_name"])
        except Exception as exc:
            # Keep the job pending. The watchdog can safely resubmit it later.
            try:
                with connect() as conn:
                    conn.execute(
                        "UPDATE jobs SET error=?, updated_at=? WHERE id=? AND status='pending'",
                        (f"Initial dispatch failed: {exc}", utcnow(), job["job_id"]),
                    )
            except Exception:
                pass


def enqueue_many(specs: list[dict]) -> list[str]:
    prepared = prepare_jobs(specs)
    if not prepared:
        return []
    with connect() as conn:
        insert_prepared_jobs(conn, prepared)
    dispatch_prepared_jobs(prepared)
    return [str(job["job_id"]) for job in prepared]


def enqueue(action_name: str, profile_id: int, payload: dict, user_id: int | None = None, max_attempts: int = 2, force: bool = False, system_managed: bool = False) -> str:
    """Queue one user or trusted scheduler job."""
    # Note: Callers cannot elevate a job through payload JSON; trusted scope is a separate internal argument and database column.
    return enqueue_many([{
        "action_name": action_name,
        "profile_id": int(profile_id),
        "payload": payload,
        "user_id": user_id,
        "max_attempts": max_attempts,
        "force": force,
        "system_managed": bool(system_managed),
    }])[0]


def _job_event_meta(payload: dict) -> dict:
    ctx = payload.get("job_context") or {}
    source = str(ctx.get("source") or payload.get("source") or "user")
    meta = {"source": source}
    if source == "automation":
        meta["automation"] = True
        meta["source_label"] = str(ctx.get("rule_name") or "automation")
        if ctx.get("rule_id") is not None:
            meta["rule_id"] = ctx.get("rule_id")
    return meta



def _remove_job_deletes_data(action_name: str, payload: dict, result: dict | None = None) -> bool:
    # Note: Disk usage refreshes only when a remove job actually requested data deletion.
    if str(action_name or "") != "remove":
        return False
    if bool((payload or {}).get("remove_data")):
        return True
    ctx = (payload or {}).get("job_context") or {}
    return bool(ctx.get("remove_data") or (result or {}).get("remove_data"))


def _clear_disk_refresh_cache(profile_id: int) -> None:
    try:
        rtorrent.clear_profile_runtime_caches(int(profile_id))
    except Exception:
        pass


def _emit_profile_disk_refresh(profile_id: int, reason: str, hash_count: int = 0, delay_seconds: int = 0) -> None:
    _clear_disk_refresh_cache(profile_id)
    _emit("disk_refresh_requested", {
        "profile_id": int(profile_id),
        "hash_count": int(hash_count or 0),
        "reason": reason,
        "delay_seconds": int(delay_seconds or 0),
    })


def _run_delayed_disk_refresh(profile_id: int, delay_seconds: int) -> None:
    key = (int(profile_id), int(delay_seconds))
    try:
        _emit_profile_disk_refresh(profile_id, "remove_data_settled", delay_seconds=delay_seconds)
    finally:
        with _disk_refresh_lock:
            current = _disk_refresh_timers.get(key)
            if current is threading.current_thread():
                _disk_refresh_timers.pop(key, None)


def _schedule_profile_disk_refresh(profile_id: int, hash_count: int = 0) -> None:
    profile_id = int(profile_id)
    now = time.monotonic()
    emit_immediately = False
    timers_to_start: list[threading.Timer] = []
    with _disk_refresh_lock:
        last_immediate = float(_disk_refresh_last_immediate.get(profile_id) or 0)
        if now - last_immediate >= _disk_refresh_min_immediate_seconds:
            _disk_refresh_last_immediate[profile_id] = now
            emit_immediately = True
        for delay_seconds in _disk_refresh_delays:
            key = (profile_id, int(delay_seconds))
            old_timer = _disk_refresh_timers.get(key)
            if old_timer:
                old_timer.cancel()
            timer = threading.Timer(float(delay_seconds), _run_delayed_disk_refresh, args=(profile_id, int(delay_seconds)))
            timer.daemon = True
            _disk_refresh_timers[key] = timer
            timers_to_start.append(timer)
    if emit_immediately:
        _emit_profile_disk_refresh(profile_id, "remove_data_done", hash_count=hash_count, delay_seconds=0)
    for timer in timers_to_start:
        timer.start()


def _emit_disk_refresh_requested(profile_id: int, action_name: str, payload: dict, result: dict | None = None) -> None:
    if not _remove_job_deletes_data(action_name, payload, result):
        return
    _schedule_profile_disk_refresh(int(profile_id), len((payload or {}).get("hashes") or []))

def _execute(profile: dict, action_name: str, payload: dict, user_id: int | None = None, system_managed: bool = False):
    """Execute a claimed job using its persisted authorization scope."""
    # Note: System scope affects only profile lookup; action payload validation and rTorrent safety checks remain unchanged.
    transfer_checkpoint = {"current": 0, "at": 0.0, "stopped": set()}

    def checkpoint(next_state: dict, current: int, total: int):
        # Note: Fast profile-transfer batches checkpoint every few items or once per second, avoiding one growing SQLite JSON write per torrent while keeping restart progress bounded.
        job_id = payload.get("__job_id")
        if not job_id:
            return
        if action_name == "profile_transfer":
            now = time.monotonic()
            is_final = int(total or 0) > 0 and int(current or 0) >= int(total or 0)
            item_delta = int(current or 0) - int(transfer_checkpoint["current"] or 0)
            time_delta = now - float(transfer_checkpoint["at"] or 0.0)
            # What a torrent did before it was stopped has to be on disk before it is stopped.
            stopped = {(h, bool(before.get("moving"))) for h, before in (next_state.get("pre_states") or {}).items()}
            if stopped <= transfer_checkpoint["stopped"] and not is_final and item_delta < 5 and transfer_checkpoint["at"] and time_delta < 1.0:
                return
            transfer_checkpoint["current"] = int(current or 0)
            transfer_checkpoint["at"] = now
            transfer_checkpoint["stopped"] = stopped
        _checkpoint_job(str(job_id), next_state, current, total)

    if not system_managed:
        user_paths.require_allowed_for_job(int(profile["id"]), action_name, payload, int(user_id or default_user_id()))
    if action_name == "smart_queue_check":
        from . import smart_queue
        return smart_queue.check(profile, user_id=user_id or default_user_id(), force=True)
    if action_name == "add_magnet":
        if bool(payload.get("start", True)):
            disk_guard.assert_can_start_download(profile)
        return rtorrent.add_magnet(profile, payload["uri"], bool(payload.get("start", True)), str(payload.get("directory") or ""), str(payload.get("label") or ""))
    if action_name == "add_torrent_raw":
        import base64
        raw = base64.b64decode(payload["data_b64"])
        if bool(payload.get("start", True)):
            disk_guard.assert_can_start_download(profile)
        return rtorrent.add_torrent_raw(profile, raw, bool(payload.get("start", True)), str(payload.get("directory") or ""), str(payload.get("label") or ""), payload.get("file_priorities") or None, first_last=bool(payload.get("first_last")))
    if action_name == "profile_transfer":
        # Note: User jobs recheck the original user's target access; trusted scheduler jobs use the validated persisted rule scope.
        target_id = int(payload.get("target_profile_id") or 0)
        if system_managed:
            target_profile = get_profile_for_system(target_id)
        else:
            actor_id = int(user_id or default_user_id())
            target_profile = get_profile(target_id, actor_id) if auth.can_write_profile(target_id, actor_id) else None
        if not target_profile:
            raise PermissionError("Write access to target profile is required")
        return rtorrent.transfer_profile(profile, target_profile, payload.get("hashes") or [], payload, checkpoint=checkpoint, resume_state=payload.get("__resume_state") or {})
    if action_name == "set_limits":
        return rtorrent.set_limits(profile, payload.get("down"), payload.get("up"))
    hashes = payload.get("hashes") or []
    if action_name in {"start", "resume", "unpause"}:
        disk_guard.assert_can_start_download(profile)
    state = payload.get("__resume_state") or {}

    return rtorrent.action(profile, hashes, action_name, payload, checkpoint=checkpoint, resume_state=state)


def _mark_running(job_id: str, attempts: int) -> bool:
    now = utcnow()
    with connect() as conn:
        cur = conn.execute(
            """UPDATE jobs
               SET status='running', attempts=?, started_at=?, heartbeat_at=?, finished_at=NULL, updated_at=?
               WHERE id=? AND status='pending'
                 AND EXISTS (SELECT 1 FROM rtorrent_profiles p WHERE p.id=jobs.profile_id)""",
            (attempts, now, now, now, job_id),
        )
        return int(cur.rowcount or 0) == 1


def _emit_torrent_refresh(profile: dict, action_name: str) -> None:
    if action_name not in {"add_magnet", "add_torrent_raw", "remove", "move", "profile_transfer", "start", "stop", "pause", "resume", "unpause", "set_label", "edit_labels", "set_ratio_group", "recheck", "recreate_files"}:
        return
    try:
        diff = torrent_cache.refresh(profile)
        profile_id = int(profile["id"])
        if diff.get("ok"):
            rows = torrent_cache.snapshot(profile_id)
            _emit("torrent_patch", {**diff, "profile_id": profile_id, "summary": cached_summary(profile_id, rows, force=True)})
        else:
            # Note: Post-job cache refresh is best-effort; the background poller owns persistent rTorrent connection-health notifications.
            return
    except Exception:
        # Note: The completed job result remains authoritative even when this optional follow-up refresh cannot reach rTorrent.
        return


# rTorrent finishes some state changes a moment after the command, so the list is read again a little later.
_STATE_REFRESH_DELAYS = (0.75, 2.5, 6.5)
_refresh_lock = threading.Lock()
_refresh_marks: dict[int, tuple[dict, str, list[float]]] = {}
_refresh_running: set[int] = set()


def _request_torrent_refresh(profile: dict, action_name: str) -> None:
    """Read the torrent list after a job, once for all jobs that end at about the same time."""
    if not _socketio:
        _emit_torrent_refresh(profile, action_name)
        return
    profile_id, now = int(profile["id"]), time.monotonic()
    follow_up = _STATE_REFRESH_DELAYS if action_name in {"start", "stop", "pause", "resume", "unpause", "recheck", "recreate_files"} else ()
    with _refresh_lock:
        waiting = _refresh_marks.get(profile_id, (None, "", []))[2]
        # The read that is due first keeps its time; the follow-up reads move to the newest job.
        last = [mark for mark in waiting[-1:] if not follow_up]
        marks = sorted({min([now, *waiting]), *last, *(now + delay for delay in follow_up)})
        _refresh_marks[profile_id] = (profile, action_name, marks)
        if profile_id in _refresh_running:
            return
        _refresh_running.add(profile_id)
    _socketio.start_background_task(_refresh_after_jobs, profile_id)


def _refresh_after_jobs(profile_id: int) -> None:
    sleep_fn = getattr(_socketio, "sleep", time.sleep)
    while True:
        with _refresh_lock:
            profile, action_name, marks = _refresh_marks.get(profile_id, ({}, "", []))
            if not marks:
                _refresh_marks.pop(profile_id, None)
                _refresh_running.discard(profile_id)
                return
            wait = marks[0] - time.monotonic()
            if wait <= 0:
                _refresh_marks[profile_id] = (profile, action_name, [mark for mark in marks if mark > time.monotonic()])
        if wait > 0:
            sleep_fn(min(wait, 0.25))
            continue
        started = time.monotonic()
        _emit_torrent_refresh(profile, action_name)
        # A list that takes seconds to read must not keep rTorrent busy all the time.
        sleep_fn(max(0.2, time.monotonic() - started))


def _fail_missing_profile(job_id: str, job: dict) -> None:
    error = "rTorrent profile is unavailable or write access was revoked"
    _set_job(job_id, "failed", error, finished=True)
    # Note: Feature state machines must observe this terminal failure just like an rTorrent execution failure.
    payload = _job_payload(job)
    _notify_feature_terminal(job_id, job, payload, False, error=error)
    _record_worker_event(
        int(job.get("profile_id") or 0),
        str(job.get("action") or ""),
        "failed",
        "Job failed: rTorrent profile is unavailable or write access was revoked",
        job_id=job_id,
        user_id=int(job.get("user_id") or 0),
        error="profile unavailable or access revoked",
        actor_type=_job_actor_type(job),
    )
    _emit("job_update", {"id": job_id, "profile_id": job.get("profile_id"), "status": "failed", "error": "profile unavailable or access revoked"})


def _load_running_payload(job_id: str, job: dict) -> dict:
    payload = json.loads(job.get("payload_json") or "{}")
    payload["__job_id"] = job_id
    payload["__resume_state"] = _job_state(job)
    return payload


def _emit_job_started(job_id: str, profile: dict, job: dict, payload: dict, attempts: int, event_meta: dict) -> None:
    _record_job_event(profile["id"], job["action"], "started", payload, job_id=job_id, user_id=int(job.get("user_id") or 0), actor_type=_job_actor_type(job))
    _emit("operation_started", {
        "job_id": job_id,
        "action": job["action"],
        "profile_id": profile["id"],
        "hashes": payload.get("hashes") or [],
        "hash_count": len(payload.get("hashes") or []),
        "bulk": len(payload.get("hashes") or []) > 1,
        **event_meta,
    })
    _emit("job_update", {"id": job_id, "profile_id": profile["id"], "status": "running", "attempts": attempts})


def _emit_destination_profile_refresh(job: dict, payload: dict, action_name: str) -> None:
    # Note: Destination refresh uses the job's persisted authority just like the transfer itself.
    if action_name != "profile_transfer":
        return
    try:
        target_profile = _profile_for_job(job, int(payload.get("target_profile_id") or 0))
        if target_profile:
            _request_torrent_refresh(target_profile, action_name)
    except Exception:
        pass


def _defer_profile_transfer_bulk_refresh(job: dict, action_name: str, payload: dict) -> bool:
    """Return true when a later sequential bulk part will perform the shared cache refresh."""
    # Note: Refresh deferral is safe only while the transfer's source/target ordered limits keep all bulk parts sequential.
    if action_name != "profile_transfer":
        return False
    profile_ids = _ordered_profile_ids(job)
    limits = _ordered_profile_limits(profile_ids)
    if profile_ids and all(limits.get(profile_id, 1) > 1 for profile_id in profile_ids):
        return False
    context = (payload or {}).get("job_context") or {}
    try:
        part = int(context.get("bulk_part") or 0)
        parts = int(context.get("bulk_parts") or 0)
    except (TypeError, ValueError):
        return False
    return parts > 1 and 0 < part < parts


def _notify_feature_terminal(job_id: str, job: dict, payload: dict, success: bool, result: dict | None = None, error: str = "") -> None:
    """Notify feature-specific durable state after a job reaches a real terminal status."""
    # Note: Centralizing terminal callbacks keeps automation, Ratio Rules and RSS consistent across success, failure, revocation and user cancellation.
    from . import automation_rules, ratio_rules, rss
    callbacks = (
        (lambda: automation_rules.record_job_success(job, payload)) if success else (lambda: automation_rules.record_job_failure(job, payload)),
        lambda: ratio_rules.record_job_result(job_id, job, payload, success, result=result or {}, error=error),
        lambda: rss.record_job_result(job_id, job, payload, success, result=result or {}, error=error),
    )
    for callback in callbacks:
        try:
            callback()
        except Exception:
            pass


def _finish_running_job(job_id: str, profile: dict, job: dict, payload: dict, result: dict | None, event_meta: dict) -> None:
    """Commit a successful job and notify feature state machines only after the mutation succeeds."""
    # Note: Automation, Ratio Rules and RSS advance durable state from worker success rather than from enqueue time.
    if not _set_job(job_id, "done", result=result, finished=True):
        return
    _notify_feature_terminal(job_id, job, payload, True, result=result or {})
    _record_job_event(profile["id"], job["action"], "done", payload, result=result or {}, job_id=job_id, user_id=int(job.get("user_id") or 0), actor_type=_job_actor_type(job))
    action_name = str(job["action"] or "")
    if action_name == "profile_transfer":
        # Everybody who watches this profile gets the message, also without access to the other one.
        result = _scrub_transfer_target_details(result)
    _emit("operation_finished", {
        "job_id": job_id,
        "action": job["action"],
        "profile_id": profile["id"],
        "hashes": payload.get("hashes") or [],
        "hash_count": len(payload.get("hashes") or []),
        "bulk": len(payload.get("hashes") or []) > 1,
        "result": result,
        **event_meta,
    })
    _emit_disk_refresh_requested(int(profile["id"]), action_name, payload, result or {})
    defer_bulk_refresh = _defer_profile_transfer_bulk_refresh(job, action_name, payload)
    if not defer_bulk_refresh:
        _request_torrent_refresh(profile, action_name)
        _emit_destination_profile_refresh(job, payload, action_name)
    _emit("job_update", {"id": job_id, "profile_id": profile["id"], "status": "done", "result": result})


def _retry_delay(job_id: str, job: dict, exc: Exception) -> float | None:
    """Return the seconds to the next attempt, or None when another attempt makes no sense."""
    if isinstance(exc, (ValueError, PermissionError, LookupError, JobFailed)):
        return None
    if int(job.get("max_attempts") or 2) > 1 and rtorrent.is_rtorrent_unavailable_error(exc):
        used = _unavailable_attempts.get(job_id, 0)
        if used < len(UNAVAILABLE_RETRY_DELAYS):
            _unavailable_attempts[job_id] = used + 1
            return float(UNAVAILABLE_RETRY_DELAYS[used])
        return None
    return FAILED_RETRY_DELAY_SECONDS if int(job.get("attempts") or 1) < int(job.get("max_attempts") or 2) else None


def _handle_job_exception(job_id: str, job: dict, payload: dict, exc: Exception) -> None:
    fresh = _job_row(job_id) or {}
    attempts = int(fresh.get("attempts") or 1)
    if fresh.get("status") != "running":
        return
    error = rtorrent.rtorrent_error_message(exc)
    result = exc.result if isinstance(exc, JobFailed) else None
    delay = _retry_delay(job_id, fresh, exc)
    status = "failed" if delay is None else "pending"
    if delay is not None:
        _retry_at[job_id] = time.monotonic() + delay
        if rtorrent.is_rtorrent_unavailable_error(exc):
            # Waiting for rTorrent does not use up the attempts of the job.
            profile = get_profile_for_system(int(fresh.get("profile_id") or 0)) or {}
            _waiting_for_rtorrent[job_id] = (str(profile.get("scgi_url") or ""), time.time())
            with connect() as conn:
                conn.execute("UPDATE jobs SET attempts=MAX(0, attempts-1) WHERE id=?", (job_id,))
        error = f"{error} Next attempt in {int(delay)} s."
    if not _set_job(job_id, status, error, result=result, finished=(status == "failed")):
        return
    exc = RuntimeError(error)
    if status == "failed":
        _notify_feature_terminal(job_id, job, payload, False, error=str(exc))
        if str(job.get("action") or "") == "set_limits":
            try:
                from . import profile_speed_limits
                profile_speed_limits.restore_limits_if_current(
                    int(job.get("profile_id") or 0),
                    payload.get("requested_limits"),
                    payload.get("previous_limits"),
                )
            except Exception:
                pass
        if str(job.get("action") or "") == "profile_transfer":
            # Note: A terminal bulk-transfer failure forces one endpoint refresh so earlier successful parts are visible even when the final deferred refresh never runs.
            try:
                source_profile = _profile_for_job(job)
                if source_profile:
                    _request_torrent_refresh(source_profile, "profile_transfer")
                _emit_destination_profile_refresh(job, payload, "profile_transfer")
            except Exception:
                pass
        _record_job_event(int(job.get("profile_id") or 0), job.get("action"), "failed", payload, error=str(exc), job_id=job_id, user_id=int(job.get("user_id") or 0), actor_type=_job_actor_type(job))
    else:
        # Note: Retried attempts are logged explicitly so transient failures are not lost between final states.
        _record_job_event(int(job.get("profile_id") or 0), job.get("action"), "retry", payload, error=str(exc), job_id=job_id, user_id=int(job.get("user_id") or 0), actor_type=_job_actor_type(job))
    # Note: Frontend lifecycle Toasts distinguish a scheduled retry from a terminal job failure.
    _emit("operation_failed", {"job_id": job_id, "action": job.get("action"), "profile_id": job.get("profile_id"), "hashes": payload.get("hashes") or [], "error": str(exc), "status": status, "retrying": status == "pending", **_job_event_meta(payload)})
    _emit("job_update", {"id": job_id, "profile_id": job.get("profile_id"), "status": status, "error": str(exc), "attempts": attempts})
    if status == "failed":
        _unavailable_attempts.pop(job_id, None)
        if result is not None:
            # Some torrents may have changed before the job failed, so the list is refreshed anyway.
            profile = _profile_for_job(job)
            if profile:
                _request_torrent_refresh(profile, str(job.get("action") or ""))


class JobFailed(RuntimeError):
    """An action that finished, but changed nothing that was asked for."""

    def __init__(self, result: dict):
        super().__init__(str(result.get("error") or "The action failed for every torrent"))
        self.result = result


def _run(runner: _Runner) -> None:
    job_id = runner.job_id
    job: dict = {}
    payload: dict = {}
    try:
        job = _job_row(job_id) or {}
        if job.get("status") != "pending":
            return
        # Note: A scheduler job keeps trusted profile resolution across delayed dispatch and retry attempts.
        profile = _profile_for_job(job)
        if not profile:
            _fail_missing_profile(job_id, job)
            return
        payload = _load_running_payload(job_id, job)
        attempts = int(job.get("attempts") or 0) + 1
        if not _mark_running(job_id, attempts):
            return
        event_meta = _job_event_meta(payload)
        _emit_job_started(job_id, profile, job, payload, attempts, event_meta)
        # Long remote operations report through this callback that they are still making progress.
        rtorrent.set_job_heartbeat(lambda: _beat(job_id))
        result = _execute(
            profile,
            job["action"],
            payload,
            user_id=int(job.get("user_id") or 0),
            system_managed=bool(int(job.get("system_managed") or 0)),
        )
        if isinstance(result, dict) and result.get("ok") is False:
            raise JobFailed(result)
        _finish_running_job(job_id, profile, job, payload, result, event_meta)
    except JobStopped:
        LOGGER.warning("Job %s stopped, because it is no longer marked as running", job_id)
    except Exception as exc:
        if not isinstance(exc, (JobFailed, ValueError, PermissionError)) and not rtorrent.is_rtorrent_unavailable_error(exc):
            LOGGER.warning("Job %s (%s) failed", job_id, job.get("action"), exc_info=True)
        try:
            _handle_job_exception(job_id, job, payload, exc)
        except Exception:
            LOGGER.exception("Could not store the failure of job %s", job_id)
    finally:
        rtorrent.set_job_heartbeat(None)
        with _scheduler_lock:
            if _runners.get(job_id) is runner:
                _runners.pop(job_id, None)
        _wake_scheduler.set()


def _parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _job_timeout_seconds(profile: dict, row) -> int:
    key = "light_job_timeout_seconds" if _is_light_job(row) else "heavy_job_timeout_seconds"
    default = 300 if _is_light_job(row) else 7200
    return _bounded_int(profile.get(key), default, 30)


def _save_heartbeats() -> None:
    now = time.monotonic()
    fresh = [runner for runner in list(_runners.values()) if runner.beat_at > runner.saved_at or now - runner.saved_at >= HEARTBEAT_INTERVAL_SECONDS]
    if not fresh:
        return
    with connect() as conn:
        conn.executemany("UPDATE jobs SET heartbeat_at=? WHERE id=? AND status='running'", [(utcnow(), runner.job_id) for runner in fresh])
    for runner in fresh:
        runner.saved_at = now


def _timeout_running_jobs() -> None:
    """End jobs that have made no progress for the configured time. A long copy that moves on is left alone."""
    now = time.monotonic()
    for runner in list(_runners.values()):
        row = _job_row(runner.job_id)
        if not row or row["status"] != "running":
            continue
        profile = _profile_for_job(row)
        limit = _job_timeout_seconds(profile or {}, row)
        if now - runner.beat_at < limit:
            continue
        message = f"No progress for {limit} seconds"
        if not _set_job(runner.job_id, "failed", message, finished=True):
            continue
        with _scheduler_lock:
            _runners.pop(runner.job_id, None)
        payload = _job_payload(row)
        _notify_feature_terminal(row["id"], row, payload, False, error=message)
        _record_worker_event(int(row.get("profile_id") or 0), str(row.get("action") or ""), "timeout", message, job_id=row["id"], user_id=int(row.get("user_id") or 0), error=message, actor_type=_job_actor_type(row))
        _emit("operation_failed", {"job_id": row["id"], "action": row.get("action"), "profile_id": row.get("profile_id"), "hashes": payload.get("hashes") or [], "error": message, "source": "watchdog"})
        _emit("job_update", {"id": row["id"], "profile_id": row.get("profile_id"), "status": "failed", "error": message})


def _take_over_orphans() -> None:
    """Continue jobs of a process that was restarted, from their last checkpoint."""
    now_ts = time.time()
    with connect() as conn:
        rows = conn.execute("SELECT id,user_id,profile_id,system_managed,action,heartbeat_at,updated_at FROM jobs WHERE status='running'").fetchall()
    for row in rows:
        if row["id"] in _runners:
            continue
        seen = _parse_ts(row.get("heartbeat_at") or row.get("updated_at"))
        if seen is not None and now_ts - seen < ORPHAN_AFTER_SECONDS:
            continue
        with connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status='pending', error=?, updated_at=? WHERE id=? AND status='running'",
                ("Resuming interrupted job from last checkpoint", utcnow(), row["id"]),
            )
        if int(cur.rowcount or 0):
            _record_worker_event(int(row.get("profile_id") or 0), str(row.get("action") or ""), "resubmitted", "Interrupted job resubmitted from checkpoint", job_id=row["id"], user_id=int(row.get("user_id") or 0), actor_type=_job_actor_type(row))
            _emit("job_update", {"id": row["id"], "profile_id": row.get("profile_id"), "status": "pending", "resumed": True})


def _scheduler_loop() -> None:
    checked_at = 0.0
    while True:
        _wake_scheduler.wait(SCHEDULER_INTERVAL_SECONDS)
        _wake_scheduler.clear()
        try:
            if time.monotonic() - checked_at >= HEARTBEAT_INTERVAL_SECONDS:
                checked_at = time.monotonic()
                _save_heartbeats()
                _timeout_running_jobs()
                _take_over_orphans()
            _start_ready_jobs()
        except Exception:
            LOGGER.exception("Job scheduler pass failed")
            time.sleep(1.0)


def start_watchdog() -> None:
    """Start the scheduler thread of this process."""
    global _watchdog_started
    with _watchdog_lock:
        if _watchdog_started:
            return
        _watchdog_started = True
        threading.Thread(target=_scheduler_loop, name="pytorrent-job-scheduler", daemon=True).start()


def _safe_json(value, fallback):
    try:
        return json.loads(value or "")
    except Exception:
        return fallback


def _job_skipped_items(result: dict) -> list[dict]:
    """Return torrents a job left alone: already in the wanted state, or gone."""
    rows = result.get("results") if isinstance((result or {}).get("results"), list) else []
    return [item for item in rows if isinstance(item, dict) and item.get("skipped")]


def _job_summary(row: dict, payload: dict, result: dict) -> str:
    ctx = payload.get("job_context") or {}
    count = int(ctx.get("hash_count") or len(payload.get("hashes") or []) or result.get("count") or 0)
    skipped_items = _job_skipped_items(result)
    parts = []
    if ctx.get("bulk_label"):
        parts.append(f"{ctx.get('bulk_label')} of {ctx.get('bulk_parts')}")
    if count:
        parts.append(("bulk " if count > 1 else "single ") + f"{count} torrent(s)")
    if ctx.get("target_path"):
        parts.append(f"target: {ctx.get('target_path')}")
    if ctx.get("remove_data"):
        parts.append("remove data")
    if ctx.get("move_data"):
        parts.append("move data")
    if result.get("count") is not None:
        parts.append(f"done: {result.get('count')}")
    if skipped_items:
        parts.append(f"nothing to do: {len(skipped_items)}")
    if result.get("errors"):
        parts.append(f"errors: {len(result.get('errors') or [])}")
    return "; ".join(parts)


_TRANSFER_TARGET_PRIVATE_KEYS = {
    "target_profile_id",
    "target_path",
    "target_allowed_roots",
    "moved_to",
    "load_directory",
}


def _scrub_transfer_target_details(value):
    """Remove destination-only profile identifiers and paths from nested transfer output."""
    # Note: Transfer results and resume state can contain target paths below the top-level payload, so redaction must be recursive.
    if isinstance(value, dict):
        return {
            key: _scrub_transfer_target_details(item)
            for key, item in value.items()
            if key not in _TRANSFER_TARGET_PRIVATE_KEYS
        }
    if isinstance(value, list):
        return [_scrub_transfer_target_details(item) for item in value]
    return value


def _public_job(row) -> dict:
    d = dict(row)
    payload = _safe_json(d.get("payload_json"), {})
    result = _safe_json(d.get("result_json"), {})
    state = _safe_json(d.get("state_json"), {})
    ctx = payload.get("job_context") or {}
    # Note: Source-profile readers cannot inspect destination identifiers or paths for a profile they cannot read.
    if str(d.get("action") or "") == "profile_transfer":
        try:
            target_id = int(payload.get("target_profile_id") or ctx.get("target_profile_id") or 0)
        except Exception:
            target_id = 0
        if target_id and not auth.can_access_profile(target_id):
            for key in ("target_profile_id", "target_path", "path", "target_allowed_roots"):
                payload.pop(key, None)
            ctx = dict(ctx)
            for key in ("target_profile_id", "target_path", "path", "target_allowed_roots"):
                ctx.pop(key, None)
            ctx["target_profile_hidden"] = True
            payload["job_context"] = ctx
            result = _scrub_transfer_target_details(result)
            state = _scrub_transfer_target_details(state)
    # Note: Keep legacy JSON fields compatible, but serialize only the same redacted objects exposed through parsed fields.
    d["payload_json"] = json.dumps(payload)
    d["result_json"] = json.dumps(result)
    d["state_json"] = json.dumps(state)
    d["payload"] = payload
    d["result"] = result
    d["state"] = state
    if bool(int(d.get("system_managed") or 0)):
        d["actor_type"] = "system"
        d["executed_by_user_id"] = None
    else:
        d["actor_type"] = "user"
        d["executed_by_user_id"] = int(d.get("user_id") or 0) or None
    d["progress_current"] = int(d.get("progress_current") or len(state.get("completed_hashes") or []))
    d["progress_total"] = int(d.get("progress_total") or len(payload.get("hashes") or []) or result.get("count") or 0)
    d["hash_count"] = int(ctx.get("hash_count") or len(payload.get("hashes") or []) or result.get("count") or 0)
    d["is_bulk"] = bool(ctx.get("bulk") or d["hash_count"] > 1)
    d["summary"] = _job_summary(d, payload, result)
    d["skipped_items"] = _job_skipped_items(result)
    d["source"] = str(ctx.get("source") or "user")
    d["source_label"] = str(ctx.get("rule_name") or ctx.get("source") or "user")
    d["is_forced"] = bool(payload.get("force_job"))
    items = ctx.get("items") or []
    if d["is_bulk"]:
        d["items_preview"] = ""
    else:
        d["items_preview"] = ", ".join([str((x or {}).get("name") or (x or {}).get("hash") or "") for x in items[:1] if x])
    return d


def _job_scope_sql(writable: bool = False, profile_id: int | None = None) -> tuple[str, tuple]:
    clauses: list[str] = []
    params: list[int] = []
    visible = auth.writable_profile_ids() if writable else auth.visible_profile_ids()
    if visible is not None:
        if not visible:
            return " WHERE 1=0", ()
        placeholders = ",".join("?" for _ in visible)
        clauses.append(f"profile_id IN ({placeholders})")
        params.extend(int(pid) for pid in visible)
    if profile_id is not None:
        clauses.append("profile_id=?")
        params.append(int(profile_id))
    if not clauses:
        return "", ()
    return " WHERE " + " AND ".join(clauses), tuple(params)


def list_jobs(limit: int = 200, offset: int = 0, profile_id: int | None = None):
    limit = max(1, min(int(limit or 50), 500))
    offset = max(0, int(offset or 0))
    where, params = _job_scope_sql(profile_id=profile_id)
    with connect() as conn:
        rows = conn.execute(f"SELECT * FROM jobs{where} ORDER BY created_at DESC LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
        # Note: Runtime counters use the same profile scope as the returned rows so frontend busy state cannot leak across profiles.
        summary = conn.execute(
            f"""
            SELECT
              COUNT(*) AS total,
              COALESCE(SUM(CASE WHEN status='running' THEN 1 ELSE 0 END), 0) AS running_total,
              COALESCE(SUM(CASE WHEN status IN ('pending', 'running') THEN 1 ELSE 0 END), 0) AS unfinished_total
            FROM jobs{where}
            """,
            params,
        ).fetchone()
    return {
        "rows": [_public_job(r) for r in rows],
        "total": int(summary["total"] or 0),
        "running_total": int(summary["running_total"] or 0),
        "unfinished_total": int(summary["unfinished_total"] or 0),
        "limit": limit,
        "offset": offset,
        "profile_id": profile_id,
    }


def _authorize_manual_job_control(row: dict, actor_user_id: int) -> None:
    """Revalidate every profile touched before a user takes control of an existing job."""
    # Note: Manually forced/retried system jobs become ordinary user jobs and cannot reuse scheduler trust.
    actor_user_id = int(actor_user_id or 0)
    profile_id = int((row or {}).get("profile_id") or 0)
    if not profile_id or not auth.can_write_profile(profile_id, actor_user_id):
        raise PermissionError("No write access to profile")
    payload = _job_payload(row)
    if str((row or {}).get("action") or "") == "profile_transfer":
        target_id = int(payload.get("target_profile_id") or 0)
        if not target_id or not auth.can_write_profile(target_id, actor_user_id):
            raise PermissionError("Write access to target profile is required")


def cancel_job(job_id: str, actor_user_id: int | None = None) -> bool:
    """Cancel only jobs that have not started running."""
    # Note: Running rTorrent operations are not interruptible, so their durable state must not pretend they were cancelled.
    row = _job_row(job_id)
    if not row or row["status"] != "pending":
        return False
    actor_id = int(actor_user_id or auth.current_user_id() or 0)
    _authorize_manual_job_control(row, actor_id)
    payload = _job_payload(row)
    now = utcnow()
    # Note: Conditional persistence closes the race where a worker could start between the initial read and cancellation.
    with connect() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status='cancelled', error='Cancelled by user', finished_at=COALESCE(finished_at, ?), updated_at=? WHERE id=? AND status='pending'",
            (now, now, job_id),
        )
        if int(cur.rowcount or 0) != 1:
            return False
    terminal_job = dict(row)
    terminal_job["user_id"] = actor_id
    terminal_job["system_managed"] = 0
    _notify_feature_terminal(job_id, terminal_job, payload, False, error="Cancelled by user")
    _record_job_event(int(row.get("profile_id") or 0), row.get("action"), "cancelled", payload, error="Cancelled by user", job_id=job_id, user_id=actor_id, actor_type="user")
    _emit("job_update", {"id": job_id, "profile_id": row.get("profile_id"), "status": "cancelled"})
    return True


def clear_jobs(profile_id: int | None = None) -> int:
    where, params = _job_scope_sql(writable=True, profile_id=profile_id)
    status_clause = "status NOT IN ('pending', 'running')"
    # Note: Job cleanup is profile-scoped by default at the API layer; profile_id=None preserves admin/global maintenance callers.
    sql = f"DELETE FROM jobs{where} AND {status_clause}" if where else f"DELETE FROM jobs WHERE {status_clause}"
    with connect() as conn:
        cur = conn.execute(sql, params)
        return int(cur.rowcount or 0)


def emergency_clear_jobs(profile_id: int | None = None, actor_user_id: int | None = None) -> int:
    """Cancel and remove pending jobs without falsifying the state of already running operations."""
    # Note: Emergency cleanup terminalizes every pending feature job before deletion so RSS, Ratio Rules and Automation cannot keep stale queued state.
    where, params = _job_scope_sql(writable=True, profile_id=profile_id)
    pending_sql = f"SELECT * FROM jobs{where} AND status='pending'" if where else "SELECT * FROM jobs WHERE status='pending'"
    actor_id = int(actor_user_id or auth.current_user_id() or 0)
    cancelled: list[dict] = []
    now = utcnow()
    with connect() as conn:
        rows = [dict(row) for row in conn.execute(pending_sql, params).fetchall()]
        for row in rows:
            cur = conn.execute(
                "UPDATE jobs SET status='cancelled', error='Emergency cancelled by user', finished_at=COALESCE(finished_at, ?), updated_at=? WHERE id=? AND status='pending'",
                (now, now, row['id']),
            )
            if int(cur.rowcount or 0) == 1:
                cancelled.append(row)

    for row in cancelled:
        payload = _job_payload(row)
        terminal_job = dict(row)
        terminal_job['user_id'] = actor_id
        terminal_job['system_managed'] = 0
        _notify_feature_terminal(row['id'], terminal_job, payload, False, error='Emergency cancelled by user')
        _record_job_event(
            int(row.get('profile_id') or 0),
            row.get('action'),
            'cancelled',
            payload,
            error='Emergency cancelled by user',
            job_id=row['id'],
            user_id=actor_id,
            actor_type='user',
        )

    # Note: Callbacks run before terminal rows are removed because automation execution state may need sibling job statuses.
    delete_sql = f"DELETE FROM jobs{where} AND status!='running'" if where else "DELETE FROM jobs WHERE status!='running'"
    with connect() as conn:
        cur = conn.execute(delete_sql, params)
        deleted = int(cur.rowcount or 0)
    _emit("job_update", {"status": "cleared", "emergency": True, "profile_id": profile_id})
    return deleted


def force_job(job_id: str, actor_user_id: int | None = None) -> bool:
    """Promote a pending job under the current user's authorization scope."""
    # Note: A manually forced scheduler job loses system_managed trust before it is submitted.
    row = _job_row(job_id)
    if not row or row['status'] != 'pending':
        return False
    actor_id = int(actor_user_id or auth.current_user_id() or 0)
    _authorize_manual_job_control(row, actor_id)
    payload = _job_payload(row)
    payload['force_job'] = True
    payload['priority_job'] = True
    with connect() as conn:
        # Note: Manual takeover succeeds only while the job is still pending, preventing a running system job from losing its execution identity mid-flight.
        cur = conn.execute(
            "UPDATE jobs SET payload_json=?, user_id=?, system_managed=0, updated_at=? WHERE id=? AND status='pending'",
            (json.dumps(payload), actor_id, utcnow(), job_id),
        )
        if int(cur.rowcount or 0) != 1:
            return False
    _record_job_event(int(row.get('profile_id') or 0), row.get('action'), 'forced', payload, job_id=job_id, user_id=actor_id, actor_type='user')
    _retry_at.pop(job_id, None)
    _emit('job_update', {'id': job_id, 'profile_id': row.get('profile_id'), 'status': 'pending', 'forced': True})
    _submit_job(job_id, row.get('action'))
    return True


def retry_job(job_id: str, actor_user_id: int | None = None) -> bool:
    """Retry a terminal job as a fresh user-authorized mutation."""
    # Note: Manual retry never inherits durable scheduler trust from the original job.
    # The checkpoint stays: it knows which torrents are done and how to finish an interrupted move.
    # Torrents that ended with an error are tried again, otherwise the retry would only repeat the old result.
    row = _job_row(job_id)
    if not row or row["status"] not in {"failed", "cancelled"}:
        return False
    actor_id = int(actor_user_id or auth.current_user_id() or 0)
    _authorize_manual_job_control(row, actor_id)
    state = rtorrent.forget_failed_results(_job_state(row))
    with connect() as conn:
        # Note: Retry cannot revive a job whose terminal state changed concurrently, and it always clears scheduler trust.
        cur = conn.execute(
            "UPDATE jobs SET status='pending', user_id=?, system_managed=0, error='', finished_at=NULL, attempts=0, heartbeat_at=NULL, state_json=?, progress_current=?, updated_at=? WHERE id=? AND status IN ('failed','cancelled')",
            (actor_id, json.dumps(state), len(state.get("completed_hashes") or []), utcnow(), job_id),
        )
        if int(cur.rowcount or 0) != 1:
            return False
    _retry_at.pop(job_id, None)
    _unavailable_attempts.pop(job_id, None)
    payload = _job_payload(row)
    _record_job_event(int(row.get("profile_id") or 0), row.get("action"), "retry", payload, job_id=job_id, user_id=actor_id, actor_type="user")
    _emit("job_update", {"id": job_id, "profile_id": row.get("profile_id"), "status": "pending"})
    _submit_job(job_id, row.get("action"))
    return True
