"""SCGI/XML-RPC transport for rTorrent.

This module owns everything between "call method X" and "here is the decoded
value": socket deadlines, concurrency limits, retry policy, the per-endpoint
circuit breaker and tolerant response parsing. Nothing here knows about
torrents.

Rules the rest of the application relies on:

* Every call ends. A silent, dripping or half-dead endpoint cannot hold a
  thread longer than the configured deadlines.
* A command that may already have been executed is never sent twice. Only
  read-only calls, or calls that provably never reached rTorrent, are retried.
* When an endpoint is down, callers fail fast instead of queueing behind each
  other. A single probe call decides when traffic is allowed again.
"""
from __future__ import annotations

import errno
import re
import socket
import threading
import time
from urllib.parse import unquote, urlparse
from xml.parsers.expat import ExpatError
from xmlrpc.client import Fault, Marshaller, ResponseError, loads

from ...config import (
    PYTORRENT_SCGI_MAX_INFLIGHT,
    PYTORRENT_SCGI_RETRIES,
    PYTORRENT_SCGI_TOTAL_TIMEOUT,
)

SCGI_MAX_RESPONSE_BYTES = 256 * 1024 * 1024
CIRCUIT_FAILURE_THRESHOLD = 3
CIRCUIT_BASE_COOLDOWN_SECONDS = 3.0
CIRCUIT_MAX_COOLDOWN_SECONDS = 30.0
MULTICALL_CHUNK_SIZE = 400
_HEAVY_METHODS = {"d.multicall2", "d.multicall.filtered", "download_list", "system.multicall"}


class RtorrentUnavailableError(ConnectionError):
    """rTorrent did not give a usable answer.

    ``ambiguous`` is True when the request had already been handed over, so the
    command may have been executed even though no answer arrived.
    """

    kind = "unavailable"

    def __init__(self, message: str, *, ambiguous: bool = False, kind: str | None = None):
        super().__init__(message)
        self.ambiguous = bool(ambiguous)
        if kind:
            self.kind = kind


class RtorrentTimeoutError(RtorrentUnavailableError, TimeoutError):
    kind = "timeout"


class RtorrentCircuitOpenError(RtorrentUnavailableError):
    """The endpoint failed repeatedly; calls are refused until a probe succeeds."""

    kind = "circuit_open"


class RtorrentBusyError(RtorrentUnavailableError):
    """All request slots of this endpoint stayed occupied for too long."""

    kind = "busy"


class RtorrentAccessError(RuntimeError):
    """The SCGI proxy or endpoint rejected the request. Retrying cannot help."""


class RtorrentProtocolError(RuntimeError):
    """The endpoint answered with something that is not XML-RPC."""


# --- XML encoding / decoding -------------------------------------------------

_XML_ILLEGAL_TEXT = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_XML_CHAR_REF = re.compile(r"&#(x[0-9a-fA-F]+|[0-9]+);")
_INT32_MIN, _INT32_MAX = -(2 ** 31), 2 ** 31 - 1


class _RtorrentMarshaller(Marshaller):
    """XML-RPC marshaller that can send 64-bit integers, which rTorrent accepts as i8."""

    dispatch = dict(Marshaller.dispatch)

    def dump_long(self, value, write):
        tag = "int" if _INT32_MIN <= value <= _INT32_MAX else "i8"
        write(f"<value><{tag}>{int(value)}</{tag}></value>\n")

    dispatch[int] = dump_long

    def dump_text(self, value, write):
        clean = _XML_ILLEGAL_TEXT.sub("", value).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        write("<value><string>")
        write(clean.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        write("</string></value>\n")

    dispatch[str] = dump_text


def encode_request(method_name: str, args: tuple) -> bytes:
    params = _RtorrentMarshaller(encoding="utf-8", allow_none=True).dumps(tuple(args))
    name = str(method_name).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        "<?xml version='1.0' encoding='utf-8'?>\n"
        f"<methodCall>\n<methodName>{name}</methodName>\n{params}</methodCall>\n"
    ).encode("utf-8")


def _drop_illegal_char_ref(match: re.Match) -> str:
    ref = match.group(1)
    try:
        code = int(ref[1:], 16) if ref[0] in "xX" else int(ref)
        char = chr(code)
    except (ValueError, OverflowError):
        return ""
    if 0xD800 <= code <= 0xDFFF or _XML_ILLEGAL_TEXT.match(char):
        return ""
    return match.group(0)


def decode_response(body: bytes):
    """Decode a methodResponse, tolerating bytes that XML forbids.

    One torrent with a broken name, or a tracker message with control
    characters, must not make the entire torrent list unreadable.
    """
    try:
        result, _ = loads(body)
    except Fault:
        raise
    except (ExpatError, ResponseError, UnicodeError, ValueError):
        text = body.decode("utf-8", "replace")
        text = _XML_CHAR_REF.sub(_drop_illegal_char_ref, _XML_ILLEGAL_TEXT.sub("", text))
        try:
            result, _ = loads(text)
        except Fault:
            raise
        except (ExpatError, ResponseError, UnicodeError, ValueError) as exc:
            raise RtorrentUnavailableError(
                "Invalid or incomplete XML-RPC response from rTorrent SCGI", ambiguous=True, kind="invalid_response",
            ) from exc
    return result[0] if len(result) == 1 else result


# --- Method classification ---------------------------------------------------

_MUTATING_PREFIXES = ("load.", "execute", "import", "schedule", "method.", "system.shutdown", "session.save", "view.")
_MUTATING_METHODS = {
    "d.erase", "d.tracker.insert", "d.add_peer", "d.delete_tied", "add_peer", "try_import",
    # start/stop/check are repeatable in theory, but a late duplicate can undo a newer user action.
    "d.check_hash", "d.start", "d.stop", "d.pause", "d.resume", "d.open", "d.close", "d.try_start", "d.try_stop",
    "d.tracker_announce", "d.tracker_announce.force", "d.create_link", "d.delete_link", "d.tracker.send_scrape",
}


def is_read_only_method(method_name: str) -> bool:
    """Return True when repeating a call after a lost answer has no side effects."""
    name = str(method_name or "")
    if name in _MUTATING_METHODS or name.startswith(_MUTATING_PREFIXES):
        return False
    # Plain setters write an absolute value, so a repeat ends in the same state.
    return True


def _calls_are_read_only(method_name: str, args: tuple) -> bool:
    if method_name != "system.multicall":
        return is_read_only_method(method_name)
    try:
        return all(is_read_only_method(str(item["methodName"])) for item in args[0])
    except Exception:
        return False


# --- Endpoint state ----------------------------------------------------------

class EndpointState:
    """Shared runtime state of one SCGI endpoint: slots, health and capabilities."""

    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self.condition = threading.Condition()
        self.in_flight = 0
        self.waiting = 0
        self.failures = 0
        self.open_until = 0.0
        self.cooldown = CIRCUIT_BASE_COOLDOWN_SECONDS
        self.probing = False
        self.last_error = ""
        self.last_success_at = 0.0
        self.last_failure_at = 0.0
        # Since when calls are running without any answer (0 = none), and since when they fail.
        self.silent_since = 0.0
        self.failing_since = 0.0
        self.calls = 0
        self.errors = 0
        self.timeouts = 0
        self.rejected = 0
        self.latency_ms = 0.0
        # How long list calls really take here; grows at once and shrinks slowly.
        self.list_seconds = 0.0
        # Capabilities differ between rTorrent versions, so they belong to the endpoint, not the process.
        self.unsupported_exec_methods: set[str] = set()
        self.exec_target_style: dict[str, int] = {}
        self.unsupported_fields: set[str] = set()
        # (can a running hash check be interrupted, time of the version check), see state.py.
        self.check_interrupt: tuple[bool, float] | None = None
        self.multicall_supported: bool | None = None

    def answer_timeout(self, base: float, *, heavy: bool, probe: bool) -> float:
        """Return how long rTorrent may stay silent before the call is given up.

        rTorrent prepares a whole answer before it sends the first byte, and it finishes
        a call that nobody waits for any more. With tens of thousands of torrents a list
        takes seconds, so giving up early would only repeat the work and never succeed.
        """
        if probe or (heavy and self.failures):
            return max(base, PYTORRENT_SCGI_TOTAL_TIMEOUT)
        if heavy:
            return max(base, min(PYTORRENT_SCGI_TOTAL_TIMEOUT, self.list_seconds * 3))
        # rTorrent answers one call at a time, so a small call may have to wait for a list.
        return min(max(base, PYTORRENT_SCGI_TOTAL_TIMEOUT), base + self.list_seconds * 2)

    def _refuse(self) -> None:
        self.rejected += 1
        wait = max(0.0, self.open_until - time.monotonic())
        raise RtorrentCircuitOpenError(
            f"rTorrent is not responding, next attempt in {wait:.0f} s (last error: {self.last_error or 'unknown'})"
        )

    def acquire(self, wait_timeout: float) -> bool:
        """Reserve one request slot. Returns True when this call is the health probe."""
        deadline = time.monotonic() + max(0.1, wait_timeout)
        with self.condition:
            self.waiting += 1
            try:
                while True:
                    now = time.monotonic()
                    is_open = self.failures >= CIRCUIT_FAILURE_THRESHOLD
                    if is_open and (now < self.open_until or self.probing):
                        self._refuse()
                    if self.in_flight < self.limit:
                        if not self.in_flight:
                            self.silent_since = time.time()
                        self.in_flight += 1
                        self.calls += 1
                        if is_open:
                            self.probing = True
                        return is_open
                    remaining = deadline - now
                    if remaining <= 0:
                        self.rejected += 1
                        raise RtorrentBusyError(
                            f"rTorrent is busy: no free request slot within {wait_timeout:.0f} s "
                            f"({self.in_flight} request(s) still running)"
                        )
                    self.condition.wait(min(remaining, 1.0))
            finally:
                self.waiting -= 1

    def release(self, *, probe: bool, error: Exception | None, elapsed: float, heavy: bool = False) -> None:
        with self.condition:
            self.in_flight = max(0, self.in_flight - 1)
            if probe:
                self.probing = False
            if error is None:
                self.failures = 0
                self.cooldown = CIRCUIT_BASE_COOLDOWN_SECONDS
                self.open_until = 0.0
                self.last_success_at = time.time()
                self.silent_since = self.last_success_at
                self.failing_since = 0.0
                if heavy:
                    self.list_seconds = max(elapsed, self.list_seconds * 0.95)
                ms = elapsed * 1000.0
                self.latency_ms = ms if not self.latency_ms else self.latency_ms * 0.8 + ms * 0.2
            else:
                self.errors += 1
                if not self.failures:
                    self.failing_since = self.silent_since or time.time()
                self.failures += 1
                self.last_error = str(error)
                self.last_failure_at = time.time()
                if isinstance(error, TimeoutError):
                    self.timeouts += 1
                if self.failures >= CIRCUIT_FAILURE_THRESHOLD:
                    self.open_until = time.monotonic() + self.cooldown
                    self.cooldown = min(CIRCUIT_MAX_COOLDOWN_SECONDS, self.cooldown * 2)
            self.condition.notify_all()

    def is_open(self) -> bool:
        with self.condition:
            return self.failures >= CIRCUIT_FAILURE_THRESHOLD and time.monotonic() < self.open_until

    def snapshot(self) -> dict:
        with self.condition:
            broken = self.failures >= CIRCUIT_FAILURE_THRESHOLD
            return {
                "state": "open" if broken else "degraded" if self.failures else "ok",
                "in_flight": self.in_flight,
                "waiting": self.waiting,
                "max_in_flight": self.limit,
                "consecutive_failures": self.failures,
                "retry_in_seconds": round(max(0.0, self.open_until - time.monotonic()), 1) if broken else 0.0,
                "last_error": self.last_error if self.failures else "",
                "last_success_at": self.last_success_at,
                "silent_seconds": round(max(0.0, time.time() - self.silent_since), 1) if self.in_flight else 0.0,
                "failing_since": self.failing_since,
                "last_failure_at": self.last_failure_at,
                "calls": self.calls,
                "errors": self.errors,
                "timeouts": self.timeouts,
                "rejected": self.rejected,
                "latency_ms": round(self.latency_ms, 1),
            }


_ENDPOINTS: dict[tuple[str, int, str], EndpointState] = {}
_ENDPOINTS_LOCK = threading.Lock()


def _endpoint_state(key: tuple[str, int, str]) -> EndpointState:
    with _ENDPOINTS_LOCK:
        state = _ENDPOINTS.get(key)
        if state is None:
            state = _ENDPOINTS[key] = EndpointState(PYTORRENT_SCGI_MAX_INFLIGHT)
        return state


def endpoint_health(url: str) -> dict:
    """Return transport health for diagnostics without contacting rTorrent."""
    try:
        return _endpoint_state(parse_scgi_url(url)).snapshot()
    except ValueError as exc:
        return {"state": "invalid", "consecutive_failures": 0, "last_error": str(exc)}


def parse_scgi_url(url: str) -> tuple[str, int, str]:
    """Split an SCGI URL into (host, port, request path).

    ``scgi://host:port/RPC2`` is a TCP endpoint. ``scgi:///run/rtorrent/rpc.socket``
    is a local socket (``network.scgi.open_local``), returned with port 0.
    """
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme != "scgi":
        raise ValueError("SCGI URL must start with scgi://")
    if not parsed.netloc and parsed.path.startswith("/"):
        return unquote(parsed.path), 0, "/RPC2"
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("SCGI URL has an invalid port") from exc
    if not parsed.hostname or not port:
        raise ValueError("SCGI URL must include host and port, e.g. scgi://127.0.0.1:5000/RPC2")
    return parsed.hostname, port, parsed.path or "/RPC2"


# --- Error classification ----------------------------------------------------

_NETWORK_ERRNOS = {
    errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED, errno.ETIMEDOUT, errno.EPIPE,
    errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENOENT,
}
# rTorrent reports these itself when it could not fork, so the command did not run.
_FORK_FAILURES = ("pipe creation failed", "resource temporarily unavailable", "try again", "temporarily unavailable")


def is_fork_failure(exc: Exception) -> bool:
    return isinstance(exc, Fault) and any(text in str(exc).lower() for text in _FORK_FAILURES)


def _as_unavailable(exc: OSError, *, sent: bool) -> RtorrentUnavailableError:
    if isinstance(exc, RtorrentUnavailableError):
        return exc
    if isinstance(exc, TimeoutError):
        where = "waiting for the answer" if sent else "connecting"
        return RtorrentTimeoutError(f"rTorrent SCGI timed out while {where}", ambiguous=sent)
    if isinstance(exc, ConnectionRefusedError):
        return RtorrentUnavailableError("rTorrent SCGI connection refused", ambiguous=False, kind="refused")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return RtorrentUnavailableError("rTorrent SCGI connection reset", ambiguous=sent, kind="reset")
    return RtorrentUnavailableError(f"rTorrent SCGI connection failed: {exc}", ambiguous=sent)


# --- Client ------------------------------------------------------------------

class ScgiMethod:
    def __init__(self, client: "ScgiRtorrentClient", name: str):
        self.client = client
        self.name = name

    def __getattr__(self, name: str):
        return ScgiMethod(self.client, f"{self.name}.{name}")

    def __call__(self, *args):
        return self.client.call(self.name, *args)


class ScgiRtorrentClient:
    """XML-RPC over SCGI client for rTorrent."""

    def __init__(self, url: str, timeout: float = 5):
        self.host, self.port, self.path = parse_scgi_url(url)
        self.timeout = max(1.0, float(timeout or 5))
        self.endpoint = _endpoint_state((self.host, self.port, self.path))

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return ScgiMethod(self, name)

    def call(self, method_name: str, *args):
        return self.request(method_name, args)

    def request(self, method_name: str, args: tuple = (), *, idempotent: bool | None = None, attempts: int | None = None):
        """Call one method.

        ``idempotent`` overrides the automatic classification: pass True for an
        ``execute.capture`` script that only reads, or False to forbid repeats.
        """
        repeatable = _calls_are_read_only(method_name, args) if idempotent is None else bool(idempotent)
        heavy = method_name in _HEAVY_METHODS
        payload = self._payload(encode_request(method_name, args))
        limit = max(1, int(attempts or PYTORRENT_SCGI_RETRIES))
        timeouts = 0
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._exchange(payload, heavy)
            except (RtorrentCircuitOpenError, RtorrentBusyError):
                raise
            except RtorrentUnavailableError as exc:
                if exc.ambiguous and not repeatable:
                    raise
                if isinstance(exc, RtorrentTimeoutError):
                    # A slow endpoint gets one more chance; more repeats only add load.
                    timeouts += 1
                    if timeouts > 1:
                        raise
                if attempt >= limit or self.endpoint.is_open():
                    raise
                time.sleep(min(2.0, 0.25 * (2 ** (attempt - 1))))

    def multicall(self, calls: list[tuple]) -> list:
        """Run many calls in few round trips.

        ``calls`` holds ``(method, *args)`` tuples. The result keeps the order;
        a call that rTorrent rejected yields a ``Fault`` instance instead of
        raising, while a transport failure raises for the entire batch.
        """
        output: list = []
        for offset in range(0, len(calls), MULTICALL_CHUNK_SIZE):
            output.extend(self._multicall_chunk(calls[offset:offset + MULTICALL_CHUNK_SIZE]))
        return output

    def _multicall_chunk(self, calls: list[tuple]) -> list:
        if self.endpoint.multicall_supported is not False:
            try:
                raw = self.call("system.multicall", [{"methodName": item[0], "params": list(item[1:])} for item in calls])
                if not isinstance(raw, (list, tuple)) or len(raw) != len(calls):
                    raise RtorrentProtocolError("rTorrent returned an incomplete system.multicall response")
                self.endpoint.multicall_supported = True
                return [self._multicall_value(value) for value in raw]
            except Fault as exc:
                message = str(exc).lower()
                if "not defined" not in message and "not exist" not in message and "unknown method" not in message:
                    raise
                self.endpoint.multicall_supported = False
        values = []
        for item in calls:
            try:
                values.append(self.call(*item))
            except Fault as exc:
                values.append(exc)
        return values

    @staticmethod
    def _multicall_value(value):
        if isinstance(value, dict) and "faultCode" in value:
            return Fault(value.get("faultCode"), str(value.get("faultString") or "rTorrent rejected the call"))
        if isinstance(value, (list, tuple)) and len(value) == 1:
            return value[0]
        return value

    def _payload(self, body: bytes) -> bytes:
        headers = (
            ("CONTENT_LENGTH", str(len(body))),
            ("SCGI", "1"),
            ("REQUEST_METHOD", "POST"),
            ("REQUEST_URI", self.path),
            ("SCRIPT_NAME", self.path),
            ("SERVER_PROTOCOL", "HTTP/1.1"),
            ("CONTENT_TYPE", "text/xml"),
        )
        blob = b"".join(key.encode() + b"\0" + value.encode() + b"\0" for key, value in headers)
        return str(len(blob)).encode("ascii") + b":" + blob + b"," + body

    def _exchange(self, payload: bytes, heavy: bool = False):
        endpoint = self.endpoint
        probe = endpoint.acquire(max(10.0, self.timeout * 2))
        started = time.monotonic()
        failure: Exception | None = None
        try:
            silence = endpoint.answer_timeout(self.timeout, heavy=heavy, probe=probe)
            raw = self._transfer(payload, started + max(self.timeout * 2, PYTORRENT_SCGI_TOTAL_TIMEOUT), silence)
            return decode_response(self._body(raw))
        except RtorrentUnavailableError as exc:
            failure = exc
            raise
        finally:
            endpoint.release(probe=probe, error=failure, elapsed=time.monotonic() - started, heavy=heavy)

    def _connect(self) -> socket.socket:
        if self.port:
            return socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.host)
            return sock
        except BaseException:
            sock.close()
            raise

    def _transfer(self, payload: bytes, deadline: float, silence: float) -> bytes:
        """Send one request and read the answer under both an idle and a total deadline."""
        sent = False
        buffer = bytearray()
        expected: int | None = None
        try:
            with self._connect() as sock:
                # A partially sent request is never executed: rTorrent waits for CONTENT_LENGTH bytes.
                sock.settimeout(max(self.timeout, min(60.0, len(payload) / 65536)))
                sock.sendall(payload)
                sent = True
                while expected is None or len(buffer) < expected:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RtorrentTimeoutError("rTorrent SCGI answer exceeded the total time limit", ambiguous=True)
                    sock.settimeout(min(silence, remaining))
                    chunk = sock.recv(262144)
                    if not chunk:
                        break
                    buffer += chunk
                    if expected is None:
                        expected = self._expected_length(buffer)
                    if len(buffer) > SCGI_MAX_RESPONSE_BYTES:
                        raise RtorrentProtocolError("rTorrent SCGI answer is too large")
        except OSError as exc:
            raise _as_unavailable(exc, sent=sent) from exc
        if not buffer:
            raise RtorrentUnavailableError("Empty response from rTorrent SCGI", ambiguous=True, kind="empty")
        if expected is not None and len(buffer) < expected:
            raise RtorrentUnavailableError("Incomplete response from rTorrent SCGI", ambiguous=True, kind="incomplete")
        return bytes(buffer)

    @staticmethod
    def _header_end(data) -> tuple[int, int]:
        for separator in (b"\r\n\r\n", b"\n\n"):
            index = data.find(separator, 0, 16384)
            if index >= 0:
                return index, len(separator)
        return -1, 0

    @classmethod
    def _expected_length(cls, data) -> int | None:
        end, size = cls._header_end(data)
        if end < 0 or bytes(data[:5]) == b"<?xml":
            return None
        match = re.search(rb"(?im)^content-length:\s*(\d+)", bytes(data[:end]))
        return end + size + int(match.group(1)) if match else None

    @classmethod
    def _body(cls, raw: bytes) -> bytes:
        if raw.lstrip()[:1] == b"<":
            return raw.strip()
        end, size = cls._header_end(raw)
        head = raw[:end] if end >= 0 else b""
        body = raw[end + size:].strip() if end >= 0 else raw.strip()
        status = re.search(rb"(?im)^(?:status:|http/\d\.\d)\s*(\d{3})", head)
        code = int(status.group(1)) if status else 200
        if code in {401, 403}:
            raise RtorrentAccessError(f"SCGI access denied (status {code}). Check the token, path and allowed addresses of the SCGI proxy.")
        if code in {429, 502, 503, 504}:
            raise RtorrentUnavailableError(f"SCGI proxy could not reach rTorrent (status {code})", ambiguous=code in {502, 504}, kind="proxy")
        if code >= 400 and not body.startswith(b"<"):
            detail = body[:120].decode("utf-8", "replace")
            raise RtorrentProtocolError(f"SCGI endpoint rejected the request (status {code}): {detail}")
        if not body:
            # rTorrent accepts connections shortly before its XML-RPC side is ready.
            raise RtorrentUnavailableError("Empty response body from rTorrent SCGI", ambiguous=True, kind="empty")
        return body


__all__ = [name for name in globals() if not name.startswith("__")]
