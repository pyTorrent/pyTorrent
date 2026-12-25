from __future__ import annotations
import errno
import hashlib
import hmac
import os
import posixpath
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse
from xmlrpc.client import Binary, Fault, dumps, loads
from pathlib import Path as LocalPath
from ...utils import human_rate, human_size
from ...db import connect, default_user_id, utcnow
from ...config import PYTORRENT_TMP_DIR, REMOTE_READ_CHUNK_BYTES, SECRET_KEY
from .transport import *


# Note: Shared runtime caches and post-check state live in the client module so split service modules keep the same process-wide behavior as the old monolith.
_DISK_USAGE_CACHE: dict[str, tuple[float, dict]] = {}
_DISK_USAGE_TTL_SECONDS = 30.0
_REMOTE_USAGE_CACHE: dict[str, tuple[float, dict]] = {}
_REMOTE_USAGE_PROFILE_HOSTS: dict[int, str] = {}
_REMOTE_USAGE_CACHE_LOCK = threading.Lock()
_REMOTE_USAGE_HOST_LOCKS: dict[str, threading.Lock] = {}
_REMOTE_USAGE_TTL_SECONDS = 2.0
_REMOTE_CPU_SAMPLES: dict[str, tuple[int, int]] = {}
_REMOTE_PUBLIC_IP_CACHE: dict[int, tuple[float, str]] = {}
_REMOTE_PUBLIC_IP_TTL_SECONDS = 6 * 60 * 60.0
PY_MANUAL_PAUSE_FIELD = "py_manual_pause"
PY_MISSING_DATA_FIELD = "py_missing_data"
# Older versions marked torrents with this label; the next refresh replaces it with PY_MISSING_DATA_FIELD.
POST_CHECK_DOWNLOAD_LABEL = "To download after check"


def _is_transient_scgi_error(exc: Exception) -> bool:
    """Return True when the same command may succeed a moment later."""
    if isinstance(exc, Fault):
        # A Fault is an answer from rTorrent; only a failed fork is worth repeating.
        return is_fork_failure(exc)
    return isinstance(exc, (ConnectionError, TimeoutError)) or getattr(exc, "errno", None) in _NETWORK_ERRNOS


def client_for(profile: dict) -> ScgiRtorrentClient:
    return ScgiRtorrentClient(profile["scgi_url"], int(profile.get("timeout_seconds") or 5))


# --- Job heartbeat -----------------------------------------------------------

_JOB_HEARTBEAT = threading.local()


def set_job_heartbeat(callback) -> None:
    """Install a callback for the current worker thread; long remote operations call it while they wait."""
    _JOB_HEARTBEAT.callback = callback


def job_heartbeat() -> None:
    callback = getattr(_JOB_HEARTBEAT, "callback", None)
    if callback:
        try:
            callback()
        except Exception:
            pass


def rt_quote(value) -> str:
    """Quote a value that is embedded in an rTorrent command string.

    load.* takes its extra commands as text such as ``d.directory.set=<value>``.
    Unquoted, a comma, semicolon, space, ``$`` or bracket ends the value early:
    the torrent lands in the wrong directory without its label, and a crafted
    value could run other rTorrent commands.
    """
    text = "".join(ch for ch in str(value or "") if ord(ch) >= 32)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _rt_execute_preview(method_name: str, call_args: tuple) -> str:
    # Note: Keep shell bodies out of logs, but include the fixed argv0 tag so failures identify the operation.
    preview = ", ".join(repr(x) for x in call_args[:3])
    args = list(call_args)
    shell_index = 1 if args and args[0] == "" else 0
    if len(args) > shell_index + 3 and args[shell_index:shell_index + 2] == ["sh", "-c"]:
        tag = str(args[shell_index + 3] or "").strip()
        if tag:
            preview += f", <script>, argv0={tag!r}"
        elif len(call_args) > 3:
            preview += ", ..."
    elif len(call_args) > 3:
        preview += ", ..."
    return f"{method_name}({preview})"


def is_rtorrent_unavailable_error(exc: Exception | str) -> bool:
    """Return True for transport/startup failures that should be presented as temporary unavailability."""
    if isinstance(exc, (Fault, RtorrentAccessError, RtorrentProtocolError)):
        return False
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if getattr(exc, "errno", None) in _NETWORK_ERRNOS:
        return True
    # Error text is all that is left when a message was stored or crossed a process boundary.
    msg = str(exc).lower()
    return any(text in msg for text in (
        "connection refused", "connection reset", "rtorrent scgi timed out", "rtorrent scgi connection",
        "empty response", "incomplete response", "invalid or incomplete xml-rpc response",
        "rtorrent is not responding", "rtorrent is busy", "could not reach rtorrent",
        "answer exceeded the total time limit", "no valid response was received from rtorrent",
    ))


def rtorrent_error_message(exc: Exception | str) -> str:
    """Return a stable user-facing rTorrent error without low-level parser/socket noise."""
    text = str(exc or "").strip()
    if not is_rtorrent_unavailable_error(exc):
        return text or "rTorrent request failed."
    kind = getattr(exc, "kind", "")
    if kind == "refused":
        reason = "rTorrent refused the connection. Check that it is running and that the SCGI address is correct."
    elif kind in {"timeout", "busy"}:
        reason = "rTorrent is not answering in time. It may still be starting, overloaded or hung."
    elif kind == "circuit_open":
        reason = text + "."
    elif kind == "proxy":
        reason = text + "."
    else:
        reason = "No valid response was received from rTorrent over SCGI."
    return f"{reason} pyTorrent will retry automatically."


# --- execute.* ---------------------------------------------------------------

def _rt_execute_target_variants(c: ScgiRtorrentClient, method: str, args: tuple) -> list[tuple]:
    # Depending on version, rTorrent either requires or rejects an empty target; the working variant is remembered per endpoint.
    variants = [("", *args), args]
    preferred = c.endpoint.exec_target_style.get(method)
    if preferred == 1:
        variants.reverse()
    return variants


def _is_rt_method_missing(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "not defined" in msg or "no such method" in msg or "unknown method" in msg


def _is_rt_target_style_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "unsupported target type" in msg or "target must be" in msg or "target type" in msg


def _rt_execute_run(c: ScgiRtorrentClient, method: str, args: tuple, *, read_only: bool = False, attempts: int | None = None):
    """Run one execute.* command with the method name and signature this rTorrent understands.

    Transport errors pass through unchanged, so callers can tell "rTorrent is
    down" from "the command failed". A command that may already be running is
    never started again; only failed forks and read-only scripts are repeated.
    """
    names = [method]
    if method.startswith("execute."):
        names.append(method.replace("execute.", "execute2.", 1))
    unsupported = c.endpoint.unsupported_exec_methods
    errors: list[str] = []
    for method_name in names:
        if method_name in unsupported:
            continue
        for call_args in _rt_execute_target_variants(c, method_name, args):
            fork_attempt = 0
            while True:
                try:
                    result = c.request(method_name, call_args, idempotent=read_only, attempts=attempts)
                    c.endpoint.exec_target_style[method_name] = 0 if len(call_args) > len(args) else 1
                    return result
                except Fault as exc:
                    fork_attempt += 1
                    if is_fork_failure(exc) and fork_attempt < 4:
                        time.sleep(0.35 * (2 ** (fork_attempt - 1)))
                        continue
                    fault = exc
                    break
            if _is_rt_method_missing(fault):
                unsupported.add(method_name)
                errors.append(f"{method_name}: method not defined")
                break
            errors.append(f"{_rt_execute_preview(method_name, call_args)}: {fault}")
            if not _is_rt_target_style_error(fault):
                raise RuntimeError("rTorrent execute failed: " + "; ".join(errors)) from fault
    raise RuntimeError("rTorrent execute failed: " + ("; ".join(errors) or "no execute method is available"))


def _rt_execute(c: ScgiRtorrentClient, method: str, *args):
    """Run rTorrent execute.* as the rTorrent user."""
    return _rt_execute_run(c, method, args)


def _rt_execute_capture_readonly(c: ScgiRtorrentClient, *args):
    """Run an execute.capture script that only reads, so a lost answer may be requested again."""
    return _rt_execute_run(c, "execute.capture", args, read_only=True)


def _is_rt_timeout_error(exc: Exception) -> bool:
    return isinstance(exc, TimeoutError)


def _rt_execute_allow_timeout(c: ScgiRtorrentClient, method: str, *args):
    """Run a command and tolerate a lost answer; the caller must verify the outcome."""
    try:
        return _rt_execute(c, method, *args)
    except RtorrentUnavailableError as exc:
        if exc.ambiguous:
            return None
        raise


def _rt_execute_once(c: ScgiRtorrentClient, method: str, *args):
    """Run one execute RPC attempt without any repeat."""
    return _rt_execute_run(c, method, args, attempts=1)


def _rt_execute_once_allow_timeout(c: ScgiRtorrentClient, method: str, *args):
    try:
        return _rt_execute_once(c, method, *args)
    except RtorrentUnavailableError as exc:
        if exc.ambiguous:
            return None
        raise


def _remote_exact_path(path: str) -> str:
    """Normalize a path reported by rTorrent. Spaces at its ends belong to the name."""
    path = str(path or "")
    if not path.strip():
        return ""
    path = posixpath.normpath(path)
    # POSIX lets normpath keep a double slash at the start, which breaks comparisons.
    return "/" + path.lstrip("/") if path.startswith("//") else path


def _remote_clean_path(path: str) -> str:
    """Normalize a path typed by a person."""
    return _remote_exact_path(str(path or "").strip())


def _remote_join(*parts: str) -> str:
    cleaned = [str(p) if index == 0 else str(p).lstrip("/") for index, p in enumerate(p for p in parts if str(p or "").strip())]
    return _remote_exact_path(posixpath.join(*cleaned)) if cleaned else ""


# --- Remote background jobs --------------------------------------------------

REMOTE_JOB_START_GRACE_SECONDS = 20.0
REMOTE_JOB_UNREACHABLE_LIMIT_SECONDS = 1800.0

_REMOTE_JOB_START = (
    'status=$1; body=$2; shift 2; pidfile=${status}.pid; umask 077; '
    # The same job may still be running after a lost answer or a pyTorrent restart: attach to it instead of starting twice.
    'if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then exit 0; fi; '
    'rm -f "$status" "${status}.tmp" "${status}.new" "$pidfile"; '
    '( rc=0; sh -c "$body" pytorrent-remote-job "$@" || rc=$?; '
    '{ if [ $rc -eq 0 ]; then echo OK; else echo "ERR $rc"; fi; cat "${status}.tmp"; } > "${status}.new"; '
    'mv -f "${status}.new" "$status"; rm -f "${status}.tmp" "$pidfile" ) > "${status}.tmp" 2>&1 < /dev/null & '
    'echo $! > "$pidfile"; if [ -f "$status" ]; then rm -f "$pidfile"; fi'
)
_REMOTE_JOB_POLL = (
    'status=$1; pidfile=${status}.pid; '
    'if [ -f "$status" ]; then head -c 4000 "$status"; '
    'elif [ -f "$pidfile" ]; then if kill -0 "$(cat "$pidfile")" 2>/dev/null; then echo RUNNING; '
    'elif [ -f "$status" ]; then head -c 4000 "$status"; else echo LOST; fi; '
    'elif [ -f "$status" ]; then head -c 4000 "$status"; else echo UNKNOWN; fi'
)


def _run_remote_job(c: ScgiRtorrentClient, kind: str, body: str, *args: str, poll_interval: float = 2.0) -> None:
    """Run a long filesystem command on the rTorrent host without holding an SCGI connection.

    The name of the status file is derived from the arguments, so repeating the
    same job attaches to a run that is still active. It is keyed with the
    application secret because /tmp may be shared with other users.
    """
    identity = "\0".join((kind, *args)).encode("utf-8", "surrogateescape")
    token = hmac.new(SECRET_KEY.encode("utf-8"), identity, hashlib.sha256).hexdigest()[:32]
    status_path = f"/tmp/pytorrent-{kind}-{token}.status"

    def start() -> None:
        _rt_execute_allow_timeout(c, "execute.throw", "sh", "-c", _REMOTE_JOB_START, f"pytorrent-{kind}-start", status_path, body, *args)

    start()
    started_at = last_contact = time.monotonic()
    delays = iter((0.05, 0.1, 0.2, 0.4, 0.8))
    lost = 0
    while True:
        time.sleep(next(delays, max(0.25, poll_interval)))
        job_heartbeat()
        try:
            output = str(_rt_execute_capture_readonly(c, "sh", "-c", _REMOTE_JOB_POLL, f"pytorrent-{kind}-poll", status_path) or "").strip()
        except Exception as exc:
            if not is_rtorrent_unavailable_error(exc) and "pipe creation failed" not in str(exc).lower():
                raise
            # The job keeps running on the remote host while rTorrent is unreachable, but not forever.
            if time.monotonic() - last_contact > REMOTE_JOB_UNREACHABLE_LIMIT_SECONDS:
                raise RtorrentUnavailableError(f"Lost contact with rTorrent while waiting for a remote {kind}", ambiguous=True) from exc
            continue
        last_contact = time.monotonic()
        first_line = output.splitlines()[0].strip() if output else "UNKNOWN"
        if first_line == "RUNNING":
            lost = 0
            continue
        if first_line == "UNKNOWN":
            # The start command got lost; starting again is safe because a running job is detected.
            if last_contact - started_at > REMOTE_JOB_START_GRACE_SECONDS:
                raise RuntimeError(f"Remote {kind} did not start on the rTorrent host")
            if last_contact - started_at > 3.0:
                start()
            continue
        if first_line == "LOST":
            lost += 1
            if lost < 3:
                continue
            raise RuntimeError(f"Remote {kind} was interrupted, probably because rTorrent was restarted")
        try:
            _rt_execute(c, "execute.throw", "rm", "-f", status_path, f"{status_path}.pid")
        except Exception:
            pass
        if first_line == "OK":
            return
        details = "\n".join(output.splitlines()[1:]).strip()
        raise RuntimeError(details or f"Remote {kind} failed: {first_line}")


# A move inside one filesystem is a rename. Between filesystems the data is copied
# to a temporary name first and the source is deleted last, so an interrupted move
# can be repeated and never leaves the only complete copy half deleted.
_REMOTE_MOVE_BODY = (
    'src=$1; dst=$2; overwrite=$3; part="${dst}.pytorrent-part"; mark="${dst}.pytorrent-moved"; '
    'there() { [ -e "$1" ] || [ -L "$1" ]; }; '
    'case "$dst" in /*[!/]*) ;; *) echo "unsafe destination: $dst"; exit 5;; esac; '
    '[ "$src" != "$dst" ] || exit 0; '
    'case "$dst/" in "$src"/*) echo "destination is inside the source: $dst"; exit 5;; esac; '
    'case "$src/" in "$dst"/*) echo "source is inside the destination: $dst"; exit 5;; esac; '
    'parent=${dst%/*}; [ -n "$parent" ] || parent=/; mkdir -p -- "$parent" || exit $?; '
    'if there "$mark"; then if there "$dst"; then rm -rf -- "$src" || exit $?; rm -f -- "$mark"; exit 0; fi; rm -f -- "$mark"; fi; '
    'if ! there "$src"; then there "$dst" && exit 0; echo "source missing: $src"; exit 3; fi; '
    'if there "$dst"; then '
    '[ "$overwrite" = 1 ] || { echo "destination already exists: $dst"; exit 6; }; fi; '
    'a=$(stat -c %d -- "$src" 2>/dev/null); b=$(stat -c %d -- "$parent" 2>/dev/null); '
    'if [ -z "$a" ] || [ "$a" = "$b" ]; then '
    'if there "$dst"; then rm -rf -- "$dst" || exit $?; fi; mv -f -- "$src" "$dst"; exit $?; fi; '
    'rm -rf -- "$part"; cp -a -- "$src" "$part" || { rc=$?; rm -rf -- "$part"; exit $rc; }; '
    'if there "$dst"; then rm -rf -- "$dst" || exit $?; fi; '
    ': > "$mark" || exit $?; mv -f -- "$part" "$dst" || { rc=$?; rm -f -- "$mark"; exit $rc; }; '
    'rm -rf -- "$src" || exit $?; rm -f -- "$mark"'
)


def _run_remote_move(c: ScgiRtorrentClient, src: str, dst: str, poll_interval: float = 2.0, *, overwrite_existing: bool = False) -> None:
    """Move data on the rTorrent host. An existing destination is replaced only on explicit request."""
    _run_remote_job(c, "move", _REMOTE_MOVE_BODY, src, dst, "1" if overwrite_existing else "0", poll_interval=poll_interval)


@dataclass
class TorrentLocation:
    """Where the payload of one torrent lives on the rTorrent host."""

    hash: str
    name: str = ""
    directory: str = ""
    is_multi_file: bool = False
    data_path: str = ""

    @property
    def owns_directory(self) -> bool:
        """True when the data path was created for this torrent only, so it may be handled as a whole."""
        return bool(self.data_path) and (not self.is_multi_file or posixpath.basename(self.data_path) == self.name)


_LOCATION_FIELDS = ("d.name", "d.directory", "d.is_multi_file", "d.base_path", "d.is_open")


def _build_location(torrent_hash: str, name, directory, is_multi_file, base_path, is_open) -> TorrentLocation:
    item = TorrentLocation(
        hash=str(torrent_hash), name=str(name or ""), directory=_remote_exact_path(directory), is_multi_file=bool(int(is_multi_file or 0)),
    )
    base = _remote_exact_path(base_path)
    # d.base_path keeps the old value after d.directory.set until the torrent is opened again,
    # so it is used only when it agrees with the directory rTorrent will really use.
    if item.is_multi_file:
        item.data_path = item.directory or base
    elif base and (not item.directory or posixpath.dirname(base) == item.directory):
        item.data_path = base
    elif item.directory and base:
        item.data_path = _remote_join(item.directory, posixpath.basename(base))
    elif item.directory and item.name:
        item.data_path = _remote_join(item.directory, item.name)
    if not item.data_path.startswith("/"):
        item.data_path = ""
    return item


def torrent_locations(c: ScgiRtorrentClient, torrent_hashes: list[str]) -> dict[str, TorrentLocation | None]:
    """Read data locations for many torrents. A missing torrent maps to None; transport errors raise."""
    hashes = [str(h) for h in torrent_hashes]
    values = c.multicall([(method, h) for h in hashes for method in _LOCATION_FIELDS])
    width = len(_LOCATION_FIELDS)
    locations: dict[str, TorrentLocation | None] = {}
    for index, h in enumerate(hashes):
        row = values[index * width:(index + 1) * width]
        fault = next((value for value in row if isinstance(value, Fault)), None)
        if fault is not None:
            if "info-hash" not in str(fault).lower():
                raise RuntimeError(f"rTorrent could not report the data path: {fault.faultString}")
            locations[h] = None
            continue
        locations[h] = _build_location(h, *row)
    return locations


def all_torrent_locations(c: ScgiRtorrentClient) -> list[TorrentLocation]:
    rows = c.call("d.multicall2", "", "main", "d.hash=", *(f"{method}=" for method in _LOCATION_FIELDS)) or []
    return [_build_location(*row) for row in rows]


def paths_overlap(first: str, second: str) -> bool:
    """Return True when the paths are equal or one contains the other."""
    a, b = first.rstrip("/") + "/", second.rstrip("/") + "/"
    return bool(first and second) and (a.startswith(b) or b.startswith(a))


class LocationIndex:
    """Data locations of all torrents, kept for the duration of one job.

    Every removal with data needs to know who else uses the directory. Reading
    that list takes seconds with tens of thousands of torrents, so it is read
    again only when it is old or the number of torrents changed behind our back.
    """

    MAX_AGE_SECONDS = 60.0

    def __init__(self, c: ScgiRtorrentClient) -> None:
        self._client = c
        self._items: dict[str, TorrentLocation] = {}
        self._read_at: float | None = None

    def all(self) -> list[TorrentLocation]:
        if self._read_at is None or time.monotonic() - self._read_at > self.MAX_AGE_SECONDS or not self._count_matches():
            read_at = time.monotonic()
            self._items = {item.hash: item for item in all_torrent_locations(self._client)}
            self._read_at = read_at
        return list(self._items.values())

    def _count_matches(self) -> bool:
        try:
            return int(self._client.call("view.size", "", "main")) == len(self._items)
        except Fault:
            return False

    def forget(self, torrent_hash: str) -> None:
        self._items.pop(str(torrent_hash), None)


def _torrent_file_paths(c: ScgiRtorrentClient, location: TorrentLocation) -> list[str]:
    """Return absolute paths of all files that belong to one torrent."""
    if not location.is_multi_file:
        return [location.data_path] if location.data_path else []
    rows = c.call("f.multicall", location.hash, "", "f.path=") or []
    return [_remote_join(location.data_path, str(row[0])) for row in rows if row and str(row[0] or "").strip()]


def _remote_paths_exist(c: ScgiRtorrentClient, paths: list[str]) -> list[bool]:
    """Check on the rTorrent host which paths exist."""
    script = 'for p in "$@"; do if [ -e "$p" ] || [ -L "$p" ]; then echo 1; else echo 0; fi; done'
    flags: list[bool] = []
    for offset in range(0, len(paths), 64):
        batch = paths[offset:offset + 64]
        lines = str(_rt_execute_capture_readonly(c, "sh", "-c", script, "pytorrent-exists", *batch) or "").split()
        if len(lines) != len(batch):
            raise RuntimeError("Cannot check paths on the rTorrent host")
        flags.extend(line == "1" for line in lines)
    return flags


def _safe_rm_rf_path(path: str) -> str:
    path = _remote_exact_path(path)
    if not path.startswith("/") or path.rstrip("/").count("/") < 2 or ".." in path.split("/"):
        # A top-level directory such as /downloads or /home is never the data of a single torrent.
        raise ValueError(f"Refusing to remove an unsafe data path: {path or '(empty)'}")
    return path


_REMOTE_RM_BODY = (
    'case "$1" in /*[!/]*) ;; *) echo "unsafe remove target: $1"; exit 5;; esac; rm -rf -- "$1"'
)


def _run_remote_rm(c: ScgiRtorrentClient, path: str, poll_interval: float = 2.0) -> None:
    """Delete data on the rTorrent host in the background, so long deletes do not block SCGI."""
    _run_remote_job(c, "rm", _REMOTE_RM_BODY, path, poll_interval=poll_interval)


def remote_can_write_directory(profile: dict, path: str) -> dict:
    """Return whether the source rTorrent OS user can write to a remote directory safely."""
    clean = _remote_clean_path(path)
    # Note: Profile transfers may touch filesystem paths, so only absolute non-root directories are probed.
    if not clean.startswith("/") or clean in {"/", "."}:
        return {"ok": False, "path": clean, "error": "unsafe destination path"}
    script = (
        'p=$1; '
        'case "$p" in /*) ;; *) echo "NO\tunsafe path"; exit 0;; esac; '
        'if [ -d "$p" ]; then '
        '  if [ -w "$p" ]; then echo "OK\tdirectory writable"; else echo "NO\tdirectory not writable"; fi; '
        '  exit 0; '
        'fi; '
        'parent=${p%/*}; [ -n "$parent" ] || parent=/; '
        'if [ -d "$parent" ] && [ -w "$parent" ]; then echo "OK\tparent writable"; else echo "NO\tparent not writable"; fi'
    )
    try:
        output = str(_rt_execute_capture_readonly(client_for(profile), "sh", "-c", script, "pytorrent-transfer-write-check", clean) or "").strip()
    except Exception as exc:
        return {"ok": False, "path": clean, "error": str(exc)}
    ok = output.startswith("OK")
    return {"ok": ok, "path": clean, "message": output.split("\t", 1)[1] if "\t" in output else output}

_REMOTE_RM_FILES_BODY = (
    'root=$1; shift; case "$root" in /*[!/]*) ;; *) echo "unsafe remove target: $root"; exit 5;; esac; rc=0; '
    'for f in "$@"; do rm -f -- "$root/$f" || rc=1; '
    # Remove only the directories that became empty because of this torrent.
    'd=$f; while case "$d" in */*) true;; *) false;; esac; do d=${d%/*}; rmdir -- "$root/$d" 2>/dev/null || break; done; done; exit $rc'
)


def _remove_torrent_data(c: ScgiRtorrentClient, torrent_hash: str, locations: LocationIndex | None = None) -> dict:
    """Delete the data of one torrent without touching anything that belongs to other torrents.

    The usual case removes the whole data path. When the torrent shares its
    directory with other torrents, or lives directly in a common directory, only
    its own files are removed, and files used by another torrent are kept.
    """
    h = str(torrent_hash)
    location = torrent_locations(c, [h]).get(h)
    if location is None:
        raise RuntimeError(f"Could not find info-hash {h}")
    data_path = _safe_rm_rf_path(location.data_path)
    protected = [_remote_exact_path(value) for value in c.multicall([("directory.default",), ("session.path",)]) if isinstance(value, str) and value.startswith("/")]
    others = [item for item in (locations or LocationIndex(c)).all() if item.hash != h and item.data_path and paths_overlap(item.data_path, data_path)]
    result: dict = {"hash": h, "removed_path": data_path}
    in_protected = any(path == data_path or path.startswith(data_path + "/") for path in protected)
    whole = location.owns_directory and not others and not in_protected
    remove_files: list[str] = []
    if not whole:
        own = _torrent_file_paths(c, location)
        used = {path for item in others for path in _torrent_file_paths(c, item)}
        remove_files = [path for path in own if path not in used]
        result["shared_data"] = True
        result["kept_files"] = len(own) - len(remove_files)
        result["removed_files"] = len(remove_files)
    c.multicall([("d.stop", h), ("d.close", h)])
    if whole:
        _run_remote_rm(c, data_path)
    elif not location.is_multi_file:
        if remove_files:
            _run_remote_rm(c, data_path)
    else:
        relative = [path[len(data_path) + 1:] for path in remove_files if path.startswith(data_path + "/")]
        for offset in range(0, len(relative), 200):
            batch = relative[offset:offset + 200]
            _run_remote_job(c, "rm-files", _REMOTE_RM_FILES_BODY, data_path, *batch)
    if result.get("kept_files") and not remove_files:
        result["removed_path"] = ""
        result["note"] = "The data was kept because another torrent uses it."
    return result


__all__ = [name for name in globals() if not name.startswith('__')]
