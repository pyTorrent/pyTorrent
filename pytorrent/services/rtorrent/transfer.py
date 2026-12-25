"""Moving torrents from one rTorrent to another.

The order of the steps keeps two rTorrents from ever using the same files at the same time and
keeps a torrent from being lost: stop on the source, save its session, load it stopped on the
target, start it there, and only then remove it from the source. Until the last step every
problem ends with the source torrent back at work.

The session of the source also holds the list of finished pieces, the file selection and the
trackers that were turned off. rTorrent accepts them from an added file, so the target does not
read all data again. It compares the size and the date of every file first and checks the files
that differ. rTorrent gives no way to set the uploaded total, so the ratio starts from zero.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass

from ..torrent_meta import BencodeReader, bencode, parse_torrent
from .client import _rt_execute_capture_readonly
from .files import export_torrent_file, iter_remote_file_chunks, read_torrent_session_bytes, torrent_export_context
from .torrents import *
from .torrents import (
    _action_summary, _create_directory, _is_missing_info_hash_error, _job_context_item, _load_commands,
    _missing_info_hash_item, _set_directory, _shared_data_owners, _unique_torrent_hashes,
)

_POST_ACTIONS = {"none", "current", "start", "stop", "pause", "check", "recheck"}
_BATCH_SIZE = 25
_SESSION_WAIT_SECONDS = 5.0
_LOAD_WAIT_SECONDS = 10.0
# Fields that describe the source rTorrent process and mean nothing in another one.
_LOCAL_FIELDS = {PY_MANUAL_PAUSE_FIELD, PY_AFTER_CHECK_FIELD}
# rTorrent 0.16.32 drops the list of finished pieces of an added file unless it is loaded as "edited".
_LOAD_KEEPING_PROGRESS = "load.raw_edited"

_READ_SIDECARS = (
    'command -v base64 >/dev/null 2>&1 || exit 0; '
    'for p in "$@"; do '
    'if [ -e "$p.new" ] || [ -e "$p.rtorrent.new" ] || [ -e "$p.libtorrent_resume.new" ]; then echo "- -"; continue; fi; '
    'for s in rtorrent libtorrent_resume; do '
    'if [ -r "$p.$s" ]; then base64 < "$p.$s" | tr -d "\\n"; else printf -- -; fi; printf " "; done; echo; done'
)

_ON_DISK_OF = (
    't=$1; shift; while [ ! -e "$t" ] && [ "$t" != / ]; do t=$(dirname -- "$t"); done; d=$(stat -c %d -- "$t" 2>/dev/null); '
    'for p in "$@"; do a=$(stat -c %d -- "$p" 2>/dev/null); if [ -n "$a" ] && [ "$a" = "$d" ]; then echo 1; else echo 0; fi; done'
)


def _bdecode(encoded: str) -> dict:
    try:
        value = BencodeReader(base64.b64decode(encoded)).parse() if encoded and encoded != "-" else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _read_sidecars(c: ScgiRtorrentClient, session_path: str, hashes: list[str]) -> dict[str, tuple[dict, dict]]:
    """Return ``(rtorrent, libtorrent_resume)`` of stopped torrents, saved after they stopped.

    New versions write session files in a separate thread, so the files are read again until they say "stopped".
    A torrent whose files never do is left out: the target then checks its data, which is slow but safe.
    """
    found: dict[str, tuple[dict, dict]] = {}
    pending = list(hashes) if session_path else []
    deadline, delay = time.monotonic() + _SESSION_WAIT_SECONDS, 0.05
    while pending:
        paths = [_remote_join(session_path, f"{h}.torrent") for h in pending]
        try:
            lines = str(_rt_execute_capture_readonly(c, "sh", "-c", _READ_SIDECARS, "pytorrent-session", *paths) or "").splitlines()
        except Fault as exc:
            LOGGER.warning("Session files cannot be read, the target will check the data: %s", exc)
            break
        for h, line in zip(list(pending), lines):
            parts = line.split()
            state, resume = (_bdecode(part) for part in parts) if len(parts) == 2 else ({}, {})
            if state and not state.get(b"state") and resume:
                found[h] = (state, resume)
                pending.remove(h)
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(delay)
        delay = min(0.5, delay * 2)
    return found


def _with_resume(data: bytes, torrent_hash: str, resume: dict) -> bytes:
    """Return the torrent file including its progress, or the plain file when it cannot be rebuilt exactly."""
    root = BencodeReader(data).parse()
    root.pop(b"rtorrent", None)
    root[b"libtorrent_resume"] = resume
    merged = bencode(root)
    return merged if parse_torrent(merged)["info_hash"] == torrent_hash.upper() else data


def _setting_commands(h: str, state: dict) -> list[tuple]:
    """Commands that repeat the settings of the source torrent on the target; a version without one of them ignores it."""
    def text(value) -> str:
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else ""

    commands: list[tuple] = [(f"d.custom{n}.set", h, text(state.get(b"custom%d" % n))) for n in range(2, 6) if state.get(b"custom%d" % n)]
    custom = state.get(b"custom")
    for key, value in (custom.items() if isinstance(custom, dict) else ()):
        if text(key) not in _LOCAL_FIELDS and text(value):
            commands.append(("d.custom.set", h, text(key), text(value)))
    if isinstance(state.get(b"priority"), int):
        commands.append(("d.priority.set", h, state[b"priority"]))
    if text(state.get(b"throttle_name")):
        commands.append(("d.throttle_name.set", h, text(state[b"throttle_name"])))
    for name in ("started", "finished"):
        if state.get(b"timestamp." + name.encode()):
            commands.append((f"d.timestamp.{name}.set", h, state[b"timestamp." + name.encode()]))
    return commands


def _set_state(c: ScgiRtorrentClient, modes: dict[str, str]) -> dict[str, dict]:
    """Bring stopped torrents to the wanted state and return the results of those that had to change."""
    running = [h for h, mode in modes.items() if mode != AFTER_CHECK_STOPPED]
    results = start_many(c, running) if running else {}
    paused = [h for h in running if modes[h] == AFTER_CHECK_PAUSED and results[h]["ok"]]
    if paused:
        results.update(pause_many(c, paused))
    return results


def _mode_of(state: dict) -> str:
    if not state["state"]:
        return AFTER_CHECK_STOPPED
    return AFTER_CHECK_PAUSED if state["paused"] or state["manual_pause"] else AFTER_CHECK_RUNNING


def profile_transfer_destination_conflicts(source_profile: dict, torrent_hashes: list[str], target_path: str) -> list[dict]:
    """Return existing destination paths that a physical profile transfer would replace."""
    hashes = _unique_torrent_hashes(torrent_hashes)
    target = _remote_clean_path(target_path)
    if not hashes or not target:
        return []
    c = client_for(source_profile)
    candidates = []
    for h, location in torrent_locations(c, hashes).items():
        src = location.data_path if location else ""
        dst = _remote_join(target, posixpath.basename(src.rstrip("/"))) if src else ""
        if src and src != dst:
            candidates.append({"hash": h, "source": src, "destination": dst})
    exists = _remote_paths_exist(c, [item["destination"] for item in candidates]) if candidates else []
    return [item for item, found in zip(candidates, exists) if found]


@dataclass
class _Entry:
    """One torrent on its way."""

    hash: str
    item: dict
    location: TorrentLocation
    on_target: bool = False   # rTorrent of the target has it, still stopped
    started: bool = False     # the target may already work with the data
    moving: bool = False      # the data is between two places
    moved: bool = False


class _Transfer:
    """One transfer job. ``saved`` survives a restart and remembers what a torrent did before it was stopped."""

    def __init__(self, source_profile: dict, target_profile: dict, payload: dict, saved: dict, save_state, finish) -> None:
        self.payload, self.saved, self.save_state, self.finish = payload, saved, save_state, finish
        self.source_profile, self.target_profile = source_profile, target_profile
        self.source, self.target = client_for(source_profile), client_for(target_profile)
        if self.source.endpoint is self.target.endpoint:
            raise ValueError("Both profiles use the same rTorrent, so there is nothing to transfer")
        self.move_data = bool(payload.get("move_data"))
        self.overwrite = payload.get("overwrite_existing") is True
        self.target_path = _remote_clean_path(payload.get("target_path") or payload.get("path") or "")
        if self.move_data and (not self.target_path.startswith("/") or self.target_path == "/"):
            raise ValueError("Missing or unsafe target path")
        self.post_action = str(payload.get("post_action") or "none").strip().lower()
        if self.post_action not in _POST_ACTIONS:
            raise ValueError("Unsupported post-transfer action")
        self.label = self._label()
        self.everything: list[TorrentLocation] = []
        self.selected: set[str] = set()

    def _label(self) -> str:
        mode = str(self.payload.get("label_mode") or "none").strip().lower()
        if mode == "custom":
            return str(self.payload.get("label_value") or "").strip()[:120]
        if mode not in {"moved_from", "moved_to"}:
            return ""
        profile = self.source_profile if mode == "moved_from" else self.target_profile
        return f"Moved {mode[6:]} {profile.get('name') or profile.get('id') or 'profile'}"[:120]

    def run(self, hashes: list[str]) -> None:
        if not hashes:
            return
        self.export = torrent_export_context(self.source_profile, client=self.source, prefer_session=True)
        self.limit = xmlrpc_size_limit(self.target_profile, client=self.target)
        known = self.target.call("system.listMethods") or []
        self.load_method = _LOAD_KEEPING_PROGRESS if _LOAD_KEEPING_PROGRESS in known else "load.raw"
        self.selected = set(hashes)
        if self.move_data:
            self.everything = all_torrent_locations(self.source)
        # Copying data to another disk can take hours, and only the torrent that is being copied should be stopped for that time.
        copied = self._needs_copying(hashes) if self.move_data else set()
        quick = [h for h in hashes if h not in copied]
        batches = [quick[offset:offset + _BATCH_SIZE] for offset in range(0, len(quick), _BATCH_SIZE)]
        for batch in batches + [[h] for h in hashes if h in copied]:
            job_heartbeat()
            self._batch(batch)

    def _needs_copying(self, hashes: list[str]) -> set[str]:
        """Return the torrents whose data lies on another disk than the target path."""
        paths = {item.hash: item.data_path for item in self.everything if item.hash in self.selected and item.data_path}
        copied = set(hashes)
        known = [h for h in hashes if h in paths]
        for offset in range(0, len(known), 64):
            batch = known[offset:offset + 64]
            try:
                output = _rt_execute_capture_readonly(self.source, "sh", "-c", _ON_DISK_OF, "pytorrent-disk", self.target_path, *(paths[h] for h in batch))
            except Fault:
                break
            copied -= {h for h, line in zip(batch, str(output or "").split()) if line == "1"}
        return copied

    def _fail(self, h: str, item: dict, exc: Exception | str, *, forget: bool = True) -> None:
        if isinstance(exc, Exception) and _is_missing_info_hash_error(exc):
            item.update(_missing_info_hash_item(h, exc, _job_context_item(self.payload, h)))
        else:
            item.update({"ok": False, "error": str(exc)})
        if forget:
            self.saved.pop(h, None)
        self.finish(h, item)

    def _release(self, entry: _Entry) -> None:
        """Give a torrent back to the source rTorrent, in the state it had before."""
        h, item = entry.hash, entry.item
        try:
            if entry.moved:
                _set_directory(self.source, entry.location, self.target_path)
                item["rollback"] = "source torrent kept and pointed at moved data"
            outcome = _set_state(self.source, {h: self.saved[h]["mode"]}).get(h) or {}
            if outcome.get("error"):
                item["rollback_error"] = outcome["error"]
        except Exception as exc:
            LOGGER.warning("Torrent %s was not restored on the source: %s", h, exc)
            item["rollback_error"] = str(exc)

    def _batch(self, hashes: list[str]) -> None:
        entries = self._prepare(hashes)
        if not entries:
            return
        try:
            # Files must be closed before the other rTorrent opens them, and the session is saved after the last byte.
            self.source.multicall([(method, entry.hash) for entry in entries for method in ("d.stop", "d.close", "d.save_full_session")])
            entries = self._load(entries)
            self._start(entries)
            self._erase(entries)
        except Exception:
            # The job stops here and can be repeated; "saved" tells the next run that copies on the target are its own.
            for entry in entries:
                if entry.hash in self.saved and not entry.started and not entry.moving:
                    self._release(entry)
            raise

    def _prepare(self, hashes: list[str]) -> list[_Entry]:
        """Check everything that can be checked before the first torrent is touched."""
        locations = torrent_locations(self.source, hashes)
        states = read_states(self.source, hashes)
        on_target = read_states(self.target, hashes)
        entries: list[_Entry] = []
        for h in hashes:
            location, state = locations[h], states[h]
            item = {
                "hash": h, "source_profile_id": int(self.source_profile.get("id") or 0), "target_profile_id": int(self.target_profile.get("id") or 0),
                "target_path": self.target_path, "move_data": self.move_data, "preserved_source_directory": not self.move_data,
                "move_data_requested": bool(self.payload.get("move_data_requested")), "move_data_downgraded": bool(self.payload.get("move_data_downgraded")),
                "post_action": self.post_action,
            }
            if h in self.saved and state is None and on_target[h] is not None:
                # An earlier run was interrupted between the removal and its confirmation.
                self.saved.pop(h)
                self.finish(h, {**item, "ok": True, "source_erase_skipped": "missing_info_hash"})
                continue
            try:
                if location is None or state is None:
                    raise MissingTorrentError(f"Could not find info-hash {h}")
                if on_target[h] is not None and h not in self.saved:
                    raise RuntimeError("The target profile already has this torrent. Nothing was changed.")
                if not location.data_path:
                    raise RuntimeError(f"Cannot determine current save directory for {h}")
                shared = _shared_data_owners(location, self.everything, self.selected)
                if shared:
                    raise RuntimeError(f"The data directory is shared with {len(shared)} other torrent(s), for example {shared[0].name}. Move them together or move the data manually.")
                wait_until_checked(self.source, h)
            except Exception as exc:
                if is_rtorrent_unavailable_error(exc):
                    raise
                self._fail(h, item, exc)
                continue
            item.update({"previous_label": state["label"], "label": self.label or state["label"]})
            entries.append(_Entry(h, item, location, on_target=on_target[h] is not None))
        entries = self._visible_on_target(entries)
        for entry in entries:
            self.saved.setdefault(entry.hash, {"mode": _mode_of(states[entry.hash])})
        if entries:
            # Saved before anything is stopped, so a repeated job still knows what was running.
            self.save_state()
        return entries

    def _visible_on_target(self, entries: list[_Entry]) -> list[_Entry]:
        """Leave out torrents whose data the target cannot see: it would download everything again."""
        if self.move_data or not entries:
            return entries
        paths = [entry.location.data_path for entry in entries]
        try:
            here, there = _remote_paths_exist(self.source, paths), _remote_paths_exist(self.target, paths)
        except Exception as exc:
            if is_rtorrent_unavailable_error(exc):
                raise
            LOGGER.warning("The data paths of both profiles cannot be compared: %s", exc)
            return entries
        visible = []
        for entry, source_has, target_has in zip(entries, here, there):
            if source_has and not target_has:
                self._fail(entry.hash, entry.item, f"The target rTorrent does not see {entry.location.data_path}. Nothing was changed.")
            else:
                visible.append(entry)
        return visible

    def _load(self, entries: list[_Entry]) -> list[_Entry]:
        """Add stopped torrents to the target and return those that arrived."""
        sidecars = _read_sidecars(self.source, str(self.export.get("session_path") or ""), [entry.hash for entry in entries if not entry.on_target])
        waiting: list[_Entry] = []
        for entry in entries:
            job_heartbeat()
            try:
                # Read first: a torrent that cannot be loaded must not have its data moved.
                data = None if entry.on_target else self._torrent_bytes(entry, sidecars.get(entry.hash, ({}, {}))[1])
                directory, base = self._place(entry)
                if data is not None:
                    _create_directory(self.target, posixpath.dirname(directory) if base else directory)
                    try:
                        self.target.call(self.load_method, "", Binary(data), *_load_commands(directory, entry.item["label"], directory_base=base))
                    except RtorrentUnavailableError as exc:
                        if not exc.ambiguous:
                            raise
                waiting.append(entry)
            except Exception as exc:
                if is_rtorrent_unavailable_error(exc):
                    raise
                entry.moving = False
                self._release(entry)
                self._fail(entry.hash, entry.item, exc)
        self._wait_for_arrival(waiting)
        commands: list[tuple] = []
        for entry in waiting:
            if entry.on_target:
                commands += _setting_commands(entry.hash, sidecars.get(entry.hash, ({}, {}))[0])
            else:
                self._release(entry)
                # It may still appear later, and then a repeated job has to know that it is its own.
                self._fail(entry.hash, entry.item, "The target rTorrent did not accept the .torrent file. Its log contains the reason.", forget=False)
        if commands:
            self.target.multicall(commands)
        return [entry for entry in waiting if entry.on_target]

    def _torrent_bytes(self, entry: _Entry, resume: dict) -> bytes:
        plain, exported = self._exported(entry.hash)
        entry.item["exported_from"] = exported.get("path")
        limit = int(self.limit.get("bytes") or XMLRPC_DEFAULT_SIZE_LIMIT_BYTES)
        # The final directory may be longer than the present one.
        longest = max(self.target_path, entry.location.data_path, key=len)

        def size(data: bytes) -> int:
            return estimate_torrent_upload_request_size(data, False, longest, entry.item["label"], directory_base=True) + 64

        if resume:
            merged = _with_resume(plain, entry.hash, resume)
            if size(merged) <= limit:
                entry.item["resume_data"] = merged is not plain
                return merged
        if size(plain) > limit:
            entry.item["skipped"] = "xmlrpc_size_limit"
            raise RuntimeError(f"Target profile XML-RPC limit is too small for {entry.hash}: {human_size(size(plain))} > {self.limit.get('human') or human_size(limit)}")
        return plain

    def _exported(self, h: str) -> tuple[bytes, dict]:
        """Read the .torrent from the session, or from where rTorrent once loaded it."""
        direct = read_torrent_session_bytes(self.source_profile, h, export_context=self.export)
        if direct is not None:
            return direct
        exported = export_torrent_file(self.source_profile, h, export_context=self.export)
        path = str(exported.get("path") or "")
        if exported.get("local"):
            return LocalPath(path).read_bytes(), exported
        data = b"".join(iter_remote_file_chunks(self.source_profile, path, client=self.source, readability_checked=bool(exported.get("readability_checked"))))
        if not data:
            raise RuntimeError(f"Cannot read exported torrent file for {h}")
        return data, exported

    def _place(self, entry: _Entry) -> tuple[str, bool]:
        """Move the data when the job asks for it; return the directory for the target and whether it is the data root itself."""
        location, item = entry.location, entry.item
        src = dst = location.data_path
        if self.move_data:
            dst = _remote_join(self.target_path, posixpath.basename(src.rstrip("/")))
        if src != dst:
            src_exists, dst_exists = _remote_paths_exist(self.source, [src, dst])
            if not src_exists and not dst_exists:
                item["skipped_data_move"] = "no data on disk yet, only the directory was changed"
            else:
                before = self.saved[entry.hash]
                if src_exists and dst_exists and not self.overwrite and not before.get("moving"):
                    raise RuntimeError(f"Destination already exists: {dst}")
                before["moving"] = entry.moving = True
                self.save_state()
                _run_remote_move(self.source, src, dst, overwrite_existing=self.overwrite)
                item.update({"moved_from": src, "moved_to": dst})
                entry.moving, entry.moved = False, True
            if entry.moved and not _remote_paths_exist(self.target, [dst])[0]:
                raise RuntimeError(f"The target rTorrent does not see {dst}. The torrent stays in the source profile and uses the moved data.")
        elif self.move_data:
            item.update({"skipped_data_move": "source and destination are the same", "moved_to": dst})
        directory = dst if location.is_multi_file else posixpath.dirname(dst.rstrip("/")) or "/"
        item.update({"load_directory": directory, "load_directory_method": "d.directory_base.set" if location.is_multi_file else "d.directory.set"})
        return directory, location.is_multi_file

    def _wait_for_arrival(self, entries: list[_Entry]) -> None:
        """load.* answers before the torrent exists, and also when rTorrent rejects the file later."""
        deadline, delay = time.monotonic() + _LOAD_WAIT_SECONDS, 0.05
        while True:
            missing = [entry for entry in entries if not entry.on_target]
            if missing:
                states = read_states(self.target, [entry.hash for entry in missing])
                for entry in missing:
                    entry.on_target = states[entry.hash] is not None
            if all(entry.on_target for entry in missing) or time.monotonic() >= deadline:
                return
            time.sleep(delay)
            delay = min(0.5, delay * 2)

    def _start(self, entries: list[_Entry]) -> None:
        """Bring the torrents to work on the target."""
        if not entries:
            return
        for entry in entries:
            entry.started = True
        hashes = [entry.hash for entry in entries]
        if self.post_action in {"check", "recheck"}:
            outcomes = check_many(self.target, hashes)
        else:
            wanted = {"start": AFTER_CHECK_RUNNING, "stop": AFTER_CHECK_STOPPED, "pause": AFTER_CHECK_PAUSED}.get(self.post_action)
            outcomes = _set_state(self.target, {h: wanted or self.saved[h]["mode"] for h in hashes})
        for entry in list(entries):
            outcome = outcomes.get(entry.hash) or {}
            entry.item["target_started"] = bool((outcome.get("after") or {}).get("state"))
            if not outcome.get("error"):
                if self.post_action not in {"none", "current"}:
                    entry.item["post_action_applied"] = self.post_action
            elif (outcome.get("after") or {}).get("error_state"):
                # The target cannot use the data. Removing a torrent from rTorrent never touches its files.
                self.target.multicall([("d.stop", entry.hash), ("d.close", entry.hash), ("d.erase", entry.hash)])
                entries.remove(entry)
                self._release(entry)
                self._fail(entry.hash, entry.item, f"The target rTorrent cannot use the data: {outcome['error']}")
            else:
                entry.item["post_action_error"] = str(outcome["error"])

    def _erase(self, entries: list[_Entry]) -> None:
        """Remove the torrents from the source; their data stays."""
        values = self.source.multicall([("d.erase", entry.hash) for entry in entries])
        for entry, value in zip(entries, values):
            if isinstance(value, Fault) and not _is_missing_info_hash_error(value):
                self._fail(entry.hash, entry.item, f"The torrent works on the target, but the source did not remove it: {value.faultString}", forget=False)
                continue
            if isinstance(value, Fault):
                entry.item["source_erase_skipped"] = "missing_info_hash"
            entry.item["ok"] = True
            self.saved.pop(entry.hash, None)
            self.finish(entry.hash, entry.item)


def transfer_profile(source_profile: dict, target_profile: dict, torrent_hashes: list[str], payload: dict | None = None, checkpoint=None, resume_state: dict | None = None) -> dict:
    """Move torrents to another rTorrent. Data stays where it is unless ``move_data`` is set."""
    hashes = _unique_torrent_hashes(torrent_hashes)
    resume_state = resume_state or {}
    completed = {str(h) for h in resume_state.get("completed_hashes") or []}
    results = list(resume_state.get("results") or [])
    saved = dict(resume_state.get("pre_states") or {})

    def save_state() -> None:
        if checkpoint:
            checkpoint({"completed_hashes": sorted(completed), "results": results, "pre_states": saved}, len(completed), len(hashes))

    def finish(h: str, item: dict) -> None:
        completed.add(h)
        results.append(item)
        save_state()

    transfer = _Transfer(source_profile, target_profile, payload or {}, saved, save_state, finish)
    transfer.run([h for h in hashes if h not in completed])
    summary = _action_summary(
        results, len(hashes), move_data=transfer.move_data, preserve_source_path=not transfer.move_data,
        target_profile_id=int(target_profile.get("id") or 0), target_path=transfer.target_path,
        label=transfer.label, post_action=transfer.post_action,
    )
    return {"errors": [], **summary}


__all__ = ["profile_transfer_destination_conflicts", "transfer_profile"]
