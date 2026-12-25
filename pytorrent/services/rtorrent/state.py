"""Torrent state model and state-changing actions.

rTorrent describes a torrent with independent flags. Their meaning was verified
on real 0.9.8, 0.15.7, 0.16.11 and 0.16.32 builds:

=======================  =====  ======  =======
situation                state  active  hashing
=======================  =====  ======  =======
stopped                  0      0       0
running                  1      1       0
paused (``d.pause``)     1      0       0
start failed (storage)   1      0       0, with a message
hash check               kept   0       1-3
=======================  =====  ======  =======

Consequences that this module takes care of:

* ``d.start`` does nothing while state is already 1. A paused torrent needs ``d.resume``.
* ``d.resume`` on a stopped torrent transfers data while the state still says "stopped".
* When a hash check ends, rTorrent activates every torrent with state 1, including paused ones.
* ``d.stop`` and ``d.pause`` abort a running hash check and leave the torrent unverified.
* ``d.pause`` does not survive an rTorrent restart.
* rTorrent has no state for "was complete, but a check found missing or damaged data"; it looks like any
  unfinished torrent. pyTorrent stops such a torrent and remembers it in ``PY_MISSING_DATA_FIELD``, until
  the torrent is started or complete again. Nothing but a start by the user downloads the data again.
* rTorrent up to 0.10 (libtorrent 0.13 and 0.14) can freeze for good when a running hash check is
  interrupted by ``d.stop``, ``d.pause``, ``d.close`` or ``d.erase``. It happened in about one of ten
  attempts on 0.9.7, 0.9.8 and 0.10.0, and never on 0.15.7 and newer. A check is therefore never
  interrupted on old versions: a stop or a pause waits for its end.
"""
from __future__ import annotations

import re
import time
from xmlrpc.client import Fault

from ...config import SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL
from .client import (
    job_heartbeat,
    POST_CHECK_DOWNLOAD_LABEL,
    PY_MANUAL_PAUSE_FIELD,
    PY_MISSING_DATA_FIELD,
    ScgiRtorrentClient,
    is_rtorrent_unavailable_error,
)

PY_AFTER_CHECK_FIELD = "py_after_check"
AFTER_CHECK_RUNNING = "running"
AFTER_CHECK_PAUSED = "paused"
AFTER_CHECK_STOPPED = "stopped"
_AFTER_CHECK_MODES = {AFTER_CHECK_RUNNING, AFTER_CHECK_PAUSED, AFTER_CHECK_STOPPED}
STATE_VERIFY_DELAYS = (0.0, 0.15, 0.35, 0.7)
START_VERIFY_DELAYS = (0.0, 0.2, 0.5, 1.0)

_STATE_FIELDS = (
    ("state", ("d.state",)),
    ("open", ("d.is_open",)),
    ("active", ("d.is_active",)),
    ("hashing", ("d.hashing",)),
    ("hash_checked", ("d.is_hash_checked",)),
    ("complete", ("d.complete",)),
    ("label", ("d.custom1",)),
    ("pause_marker", ("d.custom", PY_MANUAL_PAUSE_FIELD)),
    ("after_check", ("d.custom", PY_AFTER_CHECK_FIELD)),
    ("missing_marker", ("d.custom", PY_MISSING_DATA_FIELD)),
    ("message", ("d.message",)),
)
_NUMERIC_STATE = {"state", "open", "active", "hashing", "hash_checked", "complete"}


class MissingTorrentError(RuntimeError):
    """The torrent is not (or no longer) loaded in rTorrent."""


def is_missing_torrent_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, MissingTorrentError) or "could not find info-hash" in msg or ("info-hash" in msg and "not found" in msg)


def label_names(value) -> list[str]:
    names: list[str] = []
    for part in str(value or "").replace(";", ",").replace("|", ",").split(","):
        label = part.strip()
        if label and label not in names:
            names.append(label)
    return names


def label_value(labels: list[str]) -> str:
    return ", ".join(label for label in labels if str(label or "").strip())


def label_category(labels: list[str], known=()) -> str:
    """Return the label that other programs see as the category: a known category, else the first label set by a person."""
    own = [label for label in labels if label not in {SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL, POST_CHECK_DOWNLOAD_LABEL}]
    return next((label for label in own if label in known), own[0] if own else "")


_STORAGE_ERROR_MARKERS = (
    "could not resume download", "could not open file", "could not create file", "could not create directory",
    "storage error", "no space left", "read-only file system", "permission denied", "input/output error",
    "file chunk", "error in file", "bad data in resume", "could not prepare file",
)


def is_storage_error_message(message) -> bool:
    """Return True when rTorrent itself had to stop working on the data."""
    text = str(message or "").strip().lower()
    return bool(text) and not text.startswith("tracker:") and any(marker in text for marker in _STORAGE_ERROR_MARKERS)


MISSING_DATA_STATUS = "Missing data"


def classify(*, state: int, active: int, hashing: int, complete: int, label: str = "", message: str = "",
             pause_marker: bool = False, check_failed: bool = False, missing_marker: bool = False) -> dict:
    """Translate raw rTorrent flags into the single status used everywhere in pyTorrent."""
    state, active, hashing, complete = bool(state), bool(active), bool(hashing), bool(complete)
    labels = label_names(label)
    checking = hashing
    running = state and active and not checking
    inactive = state and not active and not checking
    error = check_failed or (inactive and not pause_marker and is_storage_error_message(message))
    paused = inactive and not error
    # Missing data and Queued are pyTorrent holds on top of a stopped, unfinished torrent.
    missing_data = not state and not checking and not complete and (missing_marker or POST_CHECK_DOWNLOAD_LABEL in labels)
    queued = not state and not checking and not complete and not missing_data and SMART_QUEUE_LABEL in labels
    if checking:
        status = "Checking"
    elif error:
        status = "Error"
    elif paused:
        status = "Paused"
    elif missing_data:
        status = MISSING_DATA_STATUS
    elif queued:
        status = "Queued"
    elif running:
        status = "Seeding" if complete else "Downloading"
    else:
        status = "Stopped"
    return {
        "status": status, "checking": checking, "running": running, "paused": paused, "error_state": error,
        "missing_data": missing_data, "queued": queued, "stopped": not state,
    }


CHECK_FAILED_MESSAGE = "The hash check could not open the data. Check that the disk is mounted and the path exists."


def failed_checks(rows: list[tuple[str, int, int]]) -> set[str]:
    """Return torrents whose hash check failed to begin, given ``(hash, hashing, open)`` of all torrents being checked.

    rTorrent checks one torrent at a time and opens its data for that; the others wait closed.
    When the data cannot be opened, for example because a disk is not mounted, the torrent keeps
    its "hashing" flag for ever. So a closed torrent waits only as long as another one is open.
    """
    if any(hashing and is_open for _h, hashing, is_open in rows):
        return set()
    return {h for h, hashing, is_open in rows if hashing and not is_open}


def _confirm_failed_checks(c: ScgiRtorrentClient) -> set[str]:
    failed: set[str] | None = None
    for attempt in range(2):
        if attempt:
            # Between two checks nothing is open for a moment.
            time.sleep(0.3)
        rows = c.call("d.multicall2", "", "hashing", "d.hash=", "d.hashing=", "d.is_open=") or []
        now = failed_checks([(str(row[0]), int(row[1] or 0), int(row[2] or 0)) for row in rows])
        failed = now if failed is None else failed & now
        if not failed:
            break
    return failed or set()


def read_states(c: ScgiRtorrentClient, hashes: list[str]) -> dict[str, dict | None]:
    """Read live states in one round trip per batch. A missing torrent maps to None.

    Transport failures raise. A dead rTorrent must never look like a stopped torrent.
    """
    wanted = [str(h or "").strip() for h in hashes if str(h or "").strip()]
    values = c.multicall([(method[0], h, *method[1:]) for h in wanted for _key, method in _STATE_FIELDS])
    states: dict[str, dict | None] = {}
    width = len(_STATE_FIELDS)
    for position, h in enumerate(wanted):
        row = values[position * width:(position + 1) * width]
        fault = next((value for value in row if isinstance(value, Fault)), None)
        if fault is not None:
            if not is_missing_torrent_error(fault):
                raise RuntimeError(f"rTorrent could not report the torrent state: {fault.faultString}")
            states[h] = None
            continue
        item: dict = {}
        for (key, _method), value in zip(_STATE_FIELDS, row):
            item[key] = int(value or 0) if key in _NUMERIC_STATE else str(value or "")
        item["manual_pause"] = item.pop("pause_marker").startswith("1")
        states[h] = item
    waiting = [h for h, item in states.items() if item and item["hashing"] and not item["open"]]
    failed = _confirm_failed_checks(c) if waiting else set()
    for h, item in states.items():
        if item is None:
            continue
        item["check_failed"] = h in failed
        if item["check_failed"]:
            item["hashing"] = 0
            item["message"] = item["message"] or CHECK_FAILED_MESSAGE
        item.update(classify(
            state=item["state"], active=item["active"], hashing=item["hashing"], complete=item["complete"],
            label=item["label"], message=item["message"], pause_marker=item["manual_pause"], check_failed=item["check_failed"],
            missing_marker=item["missing_marker"].startswith("1"),
        ))
    return states


def read_state(c: ScgiRtorrentClient, torrent_hash: str) -> dict:
    h = str(torrent_hash or "").strip()
    if not h:
        raise ValueError("Missing torrent hash")
    state = read_states(c, [h])[h]
    if state is None:
        raise MissingTorrentError(f"Could not find info-hash {h}")
    return state


_CHECK_INTERRUPT_SINCE = (0, 15, 7)
_VERSION_TTL_SECONDS = 300.0


def can_interrupt_check(c: ScgiRtorrentClient) -> bool:
    """Return True when this rTorrent survives stopping or removing a torrent during its hash check."""
    known = c.endpoint.check_interrupt
    if known and time.monotonic() - known[1] < _VERSION_TTL_SECONDS:
        return known[0]
    numbers = re.findall(r"\d+", str(c.call("system.client_version")))
    safe = tuple(int(number) for number in numbers[:3]) >= _CHECK_INTERRUPT_SINCE
    c.endpoint.check_interrupt = (safe, time.monotonic())
    return safe


def wait_until_checked(c: ScgiRtorrentClient, torrent_hash: str, timeout: float = 120.0) -> None:
    """Return when it is safe to close or remove a torrent; raise when its hash check takes too long."""
    deadline = time.monotonic() + timeout
    delay = 0.2
    while True:
        state = read_states(c, [torrent_hash])[torrent_hash]
        if state is None or not state["checking"] or can_interrupt_check(c):
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "The hash check of this torrent is still running. Interrupting it can freeze this version of rTorrent, "
                "so try again when the check has finished."
            )
        job_heartbeat()
        time.sleep(delay)
        delay = min(3.0, delay * 1.5)


def pause_marker_value(c: ScgiRtorrentClient) -> str:
    """Return the pause marker including the rTorrent process it was set in."""
    try:
        return f"1:{int(c.call('system.pid') or 0)}"
    except Fault:
        return "1"


def _command_name(command: tuple) -> str:
    return f"{command[0]} {command[1]}" if command[0] == "d.custom.set" else command[0]


def _missing_result(h: str) -> dict:
    return {
        "hash": h, "ok": False, "error": f"Could not find info-hash {h}", "skipped": "missing_info_hash",
        "skipped_reason": "rTorrent could not find this info-hash, so pyTorrent skipped it and continued the job.",
    }


def _failure_text(errors: list[str], state: dict) -> str:
    if errors:
        return "; ".join(errors)
    if state.get("error_state"):
        return str(state.get("message") or "rTorrent reported a storage error")
    return "rTorrent did not accept the requested state"


def _apply(c: ScgiRtorrentClient, before: dict[str, dict], plans: dict[str, list[tuple]], accepted, delays) -> dict[str, dict]:
    """Send planned commands for many torrents and confirm each result against its live state.

    A lost answer is not an error by itself: the live state decides whether the
    commands took effect, so nothing is reported or repeated blindly.
    """
    results: dict[str, dict] = {}
    if not plans:
        return results
    calls = [(h, command) for h, commands in plans.items() for command in commands]
    errors: dict[str, list[str]] = {h: [] for h in plans}
    answer_lost = False
    try:
        for (h, command), value in zip(calls, c.multicall([(command[0], h, *command[1:]) for h, command in calls])):
            if isinstance(value, Fault) and not is_missing_torrent_error(value):
                errors[h].append(f"{command[0]}: {value.faultString}")
    except Exception as exc:
        if not is_rtorrent_unavailable_error(exc) or not getattr(exc, "ambiguous", False):
            raise
        answer_lost = True

    waiting = list(plans)
    live: dict[str, dict | None] = {}
    for delay in delays:
        if delay:
            time.sleep(delay)
        live.update(read_states(c, waiting))
        waiting = [h for h in waiting if live.get(h) is not None and not accepted(h, live[h])]
        if not waiting:
            break
    for h, commands in plans.items():
        after = live.get(h)
        if after is None:
            results[h] = _missing_result(h)
            continue
        result: dict = {"hash": h, "ok": bool(accepted(h, after)), "before": before[h], "after": after,
                        "commands": [_command_name(command) for command in commands]}
        if errors[h]:
            result["ignored_errors" if result["ok"] else "errors"] = errors[h]
        if answer_lost:
            result["answer_lost"] = True
        if not result["ok"]:
            result["error"] = _failure_text(errors[h], after)
        results[h] = result
    return results


def _change_many(c: ScgiRtorrentClient, hashes: list[str], planner, accepted, delays=STATE_VERIFY_DELAYS) -> dict[str, dict]:
    """Plan and run a state change for many torrents in a handful of round trips.

    ``planner(before)`` returns ``(commands, skipped reason)``; no commands means nothing has to change.
    """
    wanted = list(dict.fromkeys(str(h or "").strip() for h in hashes if str(h or "").strip()))
    states = read_states(c, wanted)
    results: dict[str, dict] = {}
    plans: dict[str, list[tuple]] = {}
    for h in wanted:
        state = states[h]
        if state is None:
            results[h] = _missing_result(h)
            continue
        commands, skipped = planner(state)
        if commands:
            plans[h] = commands
        else:
            results[h] = {"hash": h, "ok": True, "skipped": skipped, "before": state, "after": state, "commands": []}
    before = {h: states[h] for h in plans}
    results.update(_apply(c, before, plans, accepted, delays))
    return {h: results[h] for h in wanted}


def _single(results: dict[str, dict]) -> dict:
    result = next(iter(results.values()), None)
    if result is None:
        raise ValueError("Missing torrent hash")
    if result.get("skipped") == "missing_info_hash":
        raise MissingTorrentError(result["error"])
    return result


_START_HOLD_LABELS = {POST_CHECK_DOWNLOAD_LABEL, SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL}


def _clear_marker_commands(before: dict, remove_labels=frozenset(), add_label: str = "") -> list[tuple]:
    commands: list[tuple] = []
    if before.get("manual_pause"):
        commands.append(("d.custom.set", PY_MANUAL_PAUSE_FIELD, ""))
    if before.get("after_check"):
        commands.append(("d.custom.set", PY_AFTER_CHECK_FIELD, ""))
    labels = label_names(before.get("label"))
    wanted = [x for x in labels if x not in remove_labels or x == add_label]
    if add_label and add_label not in wanted:
        wanted.append(add_label)
    if wanted != labels:
        commands.append(("d.custom1.set", label_value(wanted)))
    return commands


_RESET_AND_START = [("d.stop",), ("d.close",), ("d.open",), ("d.start",)]


def _plan_start(before: dict) -> tuple[list[tuple], str]:
    commands = _clear_marker_commands(before, _START_HOLD_LABELS)
    if before.get("missing_marker"):
        commands.append(("d.custom.set", PY_MISSING_DATA_FIELD, ""))
    if before["checking"]:
        # rTorrent starts the torrent by itself when the check ends, provided that state is 1.
        if not before["state"]:
            commands.append(("d.start",))
    elif before["check_failed"]:
        commands += _RESET_AND_START
    elif before["running"]:
        pass
    elif before["paused"] and before["hash_checked"]:
        commands.append(("d.resume",))
    elif before["state"]:
        # Failed start, or a check aborted by a pause: d.start is ignored until the state is reset.
        commands += _RESET_AND_START
    else:
        commands += [("d.open",), ("d.start",)]
    return commands, "already_active"


def _guarded(planner, guard):
    """Let a caller veto a change based on the live state; ``guard(before)`` returns the reason or ''."""
    if guard is None:
        return planner

    def plan(before: dict) -> tuple[list[tuple], str]:
        reason = guard(before)
        return ([], reason) if reason else planner(before)
    return plan


def start_many(c: ScgiRtorrentClient, hashes: list[str], *, guard=None) -> dict[str, dict]:
    """Make torrents run, whatever state they are in now."""
    def accepted(_h: str, state: dict) -> bool:
        return bool(state["state"]) and (bool(state["active"]) or bool(state["hashing"]))

    results = _change_many(c, hashes, _guarded(_plan_start, guard), accepted, START_VERIFY_DELAYS)
    # rTorrent sometimes accepts d.start without effect; one full reset is the proven way out.
    # A storage error is left alone, because another attempt would only hide its cause.
    stuck = {h: item for h, item in results.items() if not item["ok"] and item.get("after") and not item["after"]["error_state"]}
    if stuck:
        recovered = _apply(c, {h: item["after"] for h, item in stuck.items()}, {h: list(_RESET_AND_START) for h in stuck}, accepted, START_VERIFY_DELAYS)
        for h, item in recovered.items():
            if item.get("after"):
                item["before"] = stuck[h]["before"]
                item["commands"] = stuck[h]["commands"] + item["commands"]
                item["recovery"] = "stop_close_open_start"
            results[h] = item
    return results


def pause_many(c: ScgiRtorrentClient, hashes: list[str]) -> dict[str, dict]:
    """Pause running torrents and remember that this was the user's decision."""
    marker = pause_marker_value(c)

    def plan(before: dict) -> tuple[list[tuple], str]:
        if not before["state"]:
            return [], "already_stopped"
        commands: list[tuple] = [("d.custom.set", PY_MANUAL_PAUSE_FIELD, marker)]
        if before["checking"]:
            # d.pause would abort the check, so the pause is applied when the check ends.
            commands.append(("d.custom.set", PY_AFTER_CHECK_FIELD, AFTER_CHECK_PAUSED))
        elif before["active"]:
            commands.append(("d.pause",))
        return commands, ""

    def accepted(_h: str, state: dict) -> bool:
        if state["checking"]:
            return state["after_check"] == AFTER_CHECK_PAUSED
        return bool(state["state"]) and not state["active"] and state["manual_pause"]

    results = _change_many(c, hashes, plan, accepted)
    for item in results.values():
        if (item.get("before") or {}).get("checking") and item["ok"] and not item.get("skipped"):
            item["deferred"] = "after_hash_check"
    return results


def _plan_stop(before: dict, add_label: str = "", *, can_interrupt: bool = True) -> tuple[list[tuple], str]:
    commands = _clear_marker_commands(before, _START_HOLD_LABELS if add_label else frozenset(), add_label)
    if before["checking"] and not can_interrupt:
        commands = [item for item in commands if item[:2] != ("d.custom.set", PY_AFTER_CHECK_FIELD)]
        # A torrent that was complete has to be marked when this check finds damage.
        was_complete = parse_after_check(before.get("after_check") or "")[1]
        commands.append(("d.custom.set", PY_AFTER_CHECK_FIELD, f"{AFTER_CHECK_STOPPED}:1" if was_complete else AFTER_CHECK_STOPPED))
    elif before["checking"]:
        # Stop cancels the check. d.stop alone is ignored when the torrent was not running before.
        commands += [("d.stop",), ("d.close",)]
    elif before["check_failed"]:
        commands += [("d.stop",), ("d.close",)]
    elif before["state"]:
        commands.append(("d.stop",))
    elif before["active"]:
        # Transferring although stopped: rTorrent ignores d.stop until the state is consistent again.
        commands += [("d.start",), ("d.stop",)]
    return commands, "already_stopped"


def stop_many(c: ScgiRtorrentClient, hashes: list[str], *, guard=None, add_label: str = "") -> dict[str, dict]:
    """Stop torrents. ``add_label`` is set in the same request, so nobody sees a stopped torrent without it."""
    def plan(before: dict) -> tuple[list[tuple], str]:
        return _plan_stop(before, add_label, can_interrupt=not before["checking"] or can_interrupt_check(c))

    def accepted(_h: str, state: dict) -> bool:
        if state["checking"]:
            return parse_after_check(state["after_check"])[0] == AFTER_CHECK_STOPPED
        return not state["state"] and not state["active"]

    results = _change_many(c, hashes, _guarded(plan, guard), accepted)
    for item in results.values():
        if item["ok"] and item["after"]["checking"]:
            item["deferred"] = "after_hash_check"
    return results


def edit_labels(c: ScgiRtorrentClient, changes: dict[str, tuple[set, set]]) -> tuple[list[str], list[str]]:
    """Add and remove single labels on many torrents. ``changes`` maps hash to (add, remove).

    Labels are read right before the change, so a label that the user has just set is kept.
    Returns (changed hashes, failed hashes); missing torrents are neither.
    """
    hashes = list(changes)
    if not hashes:
        return [], []
    writes: dict[str, str] = {}
    failed: list[str] = []
    for h, value in zip(hashes, c.multicall([("d.custom1", h) for h in hashes])):
        if isinstance(value, Fault):
            if not is_missing_torrent_error(value):
                failed.append(h)
            continue
        add, remove = changes[h]
        labels = label_names(value)
        wanted = [x for x in labels if x not in remove] + sorted(x for x in add if x not in labels)
        if wanted != labels:
            writes[h] = label_value(wanted)
    changed: list[str] = []
    for h, value in zip(writes, c.multicall([("d.custom1.set", h, label) for h, label in writes.items()]) if writes else []):
        if not isinstance(value, Fault):
            changed.append(h)
        elif not is_missing_torrent_error(value):
            failed.append(h)
    return changed, failed


def check_many(c: ScgiRtorrentClient, hashes: list[str], *, after: str | None = None) -> dict[str, dict]:
    """Start hash checks and store on each torrent what has to happen when the check ends.

    The intent is kept in rTorrent, so it survives a pyTorrent restart. Intent
    and check travel in one system.multicall, so no poll can see a half-set state.
    """
    def plan(before: dict) -> tuple[list[tuple], str]:
        if before["checking"]:
            return [], "already_checking"
        mode = after
        if not mode:
            mode = AFTER_CHECK_PAUSED if before["paused"] else AFTER_CHECK_RUNNING if before["state"] else AFTER_CHECK_STOPPED
            mode = f"{mode}:{1 if before['complete'] else 0}"
        return [("d.custom.set", PY_AFTER_CHECK_FIELD, mode), ("d.check_hash",)], "already_checking"

    results = _change_many(c, hashes, plan, lambda _h, state: bool(state["after_check"]))
    for h, item in results.items():
        rejected = [text for text in (item.get("errors") or []) + (item.get("ignored_errors") or []) if text.startswith("d.check_hash")]
        if rejected:
            c.call("d.custom.set", h, PY_AFTER_CHECK_FIELD, "")
            item.update({"ok": False, "error": "; ".join(rejected)})
    return results


def start_or_resume_hash(c: ScgiRtorrentClient, torrent_hash: str) -> dict:
    return _single(start_many(c, [torrent_hash]))


def pause_hash(c: ScgiRtorrentClient, torrent_hash: str) -> dict:
    return _single(pause_many(c, [torrent_hash]))


def stop_hash(c: ScgiRtorrentClient, torrent_hash: str) -> dict:
    return _single(stop_many(c, [torrent_hash]))


def check_hash(c: ScgiRtorrentClient, torrent_hash: str, *, after: str | None = None) -> dict:
    return _single(check_many(c, [torrent_hash], after=after))


def parse_after_check(value: str) -> tuple[str, bool | None]:
    """Return (mode, was complete before the check). None means: only restore the previous state."""
    mode, _, complete = str(value or "").partition(":")
    return (mode if mode in _AFTER_CHECK_MODES else ""), {"1": True, "0": False}.get(complete)


def _call_all(c: ScgiRtorrentClient, h: str, commands: list[tuple]) -> None:
    for command, value in zip(commands, c.multicall([(item[0], h, *item[1:]) for item in commands])):
        if isinstance(value, Fault):
            if is_missing_torrent_error(value):
                raise MissingTorrentError(value.faultString)
            raise RuntimeError(f"{command[0]}: {value.faultString}")


def finish_hash_check(c: ScgiRtorrentClient, torrent_hash: str, intent: str, *, complete: bool) -> tuple[str, dict]:
    """Bring a torrent into the right state after its hash check. Returns (action, live state)."""
    h = str(torrent_hash or "")
    mode, was_complete = parse_after_check(intent)
    clear = ("d.custom.set", PY_AFTER_CHECK_FIELD, "")
    if mode == AFTER_CHECK_PAUSED:
        # rTorrent activates every torrent with state 1 right after the check, so pause and look again.
        if not read_state(c, h)["state"]:
            _call_all(c, h, [("d.start",)])
        for _attempt in range(3):
            _call_all(c, h, [("d.pause",)])
            time.sleep(0.25)
            state = read_state(c, h)
            if not state["active"]:
                break
        _call_all(c, h, [clear, ("d.custom.set", PY_MANUAL_PAUSE_FIELD, pause_marker_value(c))])
        return "restore_paused_after_check", read_state(c, h)

    damaged = was_complete is True and not complete
    if mode == AFTER_CHECK_RUNNING and not damaged:
        result = start_or_resume_hash(c, h)
        state = result["after"]
        if state["after_check"]:
            _call_all(c, h, [clear])
        return "continue_after_check", state
    if mode == AFTER_CHECK_STOPPED and complete and was_complete is False:
        # Existing data was recognised for a torrent that was added stopped: seed it.
        result = start_or_resume_hash(c, h)
        return "start_seed_after_check", result["after"]
    if damaged:
        # Never silently download data again: the disk may only be unmounted. The torrent waits for the user.
        _call_all(c, h, [("d.custom.set", PY_MISSING_DATA_FIELD, "1"), clear, ("d.stop",), ("d.close",)])
        return "mark_missing_data", read_state(c, h)
    # A torrent that was stopped during its check still has state 1 here, and rTorrent has just started it.
    _call_all(c, h, [clear])
    return "keep_stopped_after_check", stop_hash(c, h)["after"]


def update_missing_marker(c: ScgiRtorrentClient, row: dict) -> str:
    """Drop the marker of a torrent that was started or completed, and replace the label of older versions."""
    h, labels = str(row.get("hash") or ""), label_names(row.get("label"))
    old_label = POST_CHECK_DOWNLOAD_LABEL in labels
    if not old_label and not row.get("missing_marker"):
        return ""
    marker = "" if row.get("complete") or row.get("state") else "1"
    if marker and not old_label:
        return ""
    commands: list[tuple] = [("d.custom.set", PY_MISSING_DATA_FIELD, marker)]
    if old_label:
        labels = [x for x in labels if x != POST_CHECK_DOWNLOAD_LABEL]
        commands.append(("d.custom1.set", label_value(labels)))
    _call_all(c, h, commands)
    row.update({"missing_marker": marker, "label": label_value(labels), "missing_data": bool(marker)})
    return "replace_post_check_label" if marker else "clear_missing_data"


__all__ = [
    "AFTER_CHECK_PAUSED", "AFTER_CHECK_RUNNING", "AFTER_CHECK_STOPPED", "MissingTorrentError", "PY_AFTER_CHECK_FIELD",
    "check_hash", "check_many", "classify", "edit_labels", "finish_hash_check",
    "is_missing_torrent_error", "is_storage_error_message", "label_category", "label_names", "label_value", "pause_hash", "pause_many",
    "pause_marker_value", "read_state", "read_states", "start_many", "start_or_resume_hash", "stop_hash", "stop_many",
    "CHECK_FAILED_MESSAGE", "MISSING_DATA_STATUS", "update_missing_marker", "failed_checks", "can_interrupt_check", "wait_until_checked",
]
