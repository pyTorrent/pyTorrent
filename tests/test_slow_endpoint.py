"""Slow, hung and broken SCGI endpoints, played by a small server that answers one call at a time like rTorrent."""
import socket
import threading
import time
from xmlrpc.client import dumps, loads

import pytest

from pytorrent.services.rtorrent import transport


class FakeRtorrent:
    """``behaviour(method)`` returns the delay in seconds, or a string with a kind of failure."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []
        self.server = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.url = f"scgi://127.0.0.1:{self.server.getsockname()[1]}"
        self.stopped = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def close(self):
        self.stopped.set()
        self.server.close()

    def _run(self):
        while not self.stopped.is_set():
            try:
                conn, _address = self.server.accept()
            except OSError:
                return
            with conn:
                try:
                    self._answer(conn)
                except OSError:
                    pass

    def _answer(self, conn):
        data = b""
        while b"</methodCall>" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return
            data += chunk
        _params, method = loads(data[data.index(b"<?xml"):])
        self.calls.append(method)
        action = self.behaviour(method)
        if action == "hang":
            self.stopped.wait(60)
            return
        if action == "cut":
            conn.sendall(b"Status: 200 OK\r\nContent-Length: 5000\r\n\r\n<?xml version='1.0'?><methodResponse>")
            return
        if action == "drip":
            for _ in range(600):
                conn.sendall(b"S")
                if self.stopped.wait(0.1):
                    return
        self.stopped.wait(action)
        body = dumps(([["x"]] if method == "d.multicall2" else 1,), methodresponse=True).encode()
        conn.sendall(b"Status: 200 OK\r\nContent-Type: text/xml\r\nContent-Length: %d\r\n\r\n" % len(body) + body)


@pytest.fixture
def fake(monkeypatch):
    servers = []
    # The same relations as in production, only faster.
    monkeypatch.setattr(transport, "PYTORRENT_SCGI_TOTAL_TIMEOUT", 6.0)

    def start(behaviour):
        server = FakeRtorrent(behaviour)
        servers.append(server)
        return server, transport.ScgiRtorrentClient(server.url, timeout=1)

    yield start
    for server in servers:
        server.close()


def test_slow_lists_are_not_taken_for_a_hang(fake):
    server, client = fake(lambda method: 2.0 if method == "d.multicall2" else 0.0)
    # The profile allows one second, the list needs two.
    for _ in range(3):
        assert client.call("d.multicall2", "", "main", "d.hash=") == [["x"]]
    assert client.endpoint.failures == 0 and not client.endpoint.is_open()
    # Only the first call was too short; the client has learned since then.
    assert server.calls.count("d.multicall2") == 4


def test_small_calls_wait_for_a_running_list(fake):
    server, client = fake(lambda method: 2.0 if method == "d.multicall2" else 0.0)
    client.call("d.multicall2", "", "main", "d.hash=")
    errors = []

    def small():
        try:
            client.call("system.pid")
        except Exception as exc:
            errors.append(exc)

    listing = threading.Thread(target=client.call, args=("d.multicall2", "", "main", "d.hash="))
    listing.start()
    time.sleep(0.2)
    threads = [threading.Thread(target=small) for _ in range(3)]
    [thread.start() for thread in threads]
    [thread.join() for thread in [listing, *threads]]
    assert not errors and client.endpoint.failures == 0


def test_hung_endpoint_is_refused_quickly(fake):
    _server, client = fake(lambda method: "hang")
    started = time.monotonic()
    for _ in range(3):
        with pytest.raises(transport.RtorrentUnavailableError):
            client.call("system.pid")
    assert time.monotonic() - started < 6
    started = time.monotonic()
    for _ in range(50):
        with pytest.raises(transport.RtorrentCircuitOpenError):
            client.call("system.pid")
    assert time.monotonic() - started < 0.5


def test_endpoint_recovers_by_itself(fake, monkeypatch):
    monkeypatch.setattr(transport, "CIRCUIT_BASE_COOLDOWN_SECONDS", 0.3)
    state = {"answer": "cut"}
    _server, client = fake(lambda method: state["answer"])
    client.endpoint.cooldown = 0.3
    for _ in range(3):
        with pytest.raises(transport.RtorrentUnavailableError):
            client.call("system.pid")
    assert client.endpoint.is_open()
    state["answer"] = 0.0
    time.sleep(1.5)
    assert client.call("system.pid") == 1
    assert client.endpoint.failures == 0


def test_dripping_answer_ends(fake):
    _server, client = fake(lambda method: "drip")
    started = time.monotonic()
    with pytest.raises(transport.RtorrentUnavailableError):
        client.request("system.pid", attempts=1)
    assert time.monotonic() - started < 9


def test_command_with_unknown_result_is_not_repeated(fake):
    server, client = fake(lambda method: "cut")
    with pytest.raises(transport.RtorrentUnavailableError) as failure:
        client.call("d.erase", "A" * 40)
    assert failure.value.ambiguous and server.calls == ["d.erase"]
