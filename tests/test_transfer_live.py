"""Transfers between two real rTorrents. They need two targets in PYTORRENT_TEST_SCGI."""
import os
import shutil
from xmlrpc.client import Binary

import pytest

import live
from pytorrent.services import rtorrent
from pytorrent.services.rtorrent import transfer
from pytorrent.services.rtorrent.state import read_states

TARGETS = live.targets()
PAIRS = [(a, b) for a in TARGETS for b in TARGETS if a[0] != b[0]]
pytestmark = pytest.mark.skipif(not PAIRS, reason="needs two rTorrents in PYTORRENT_TEST_SCGI")


class Pair:
    def __init__(self, source, target, work):
        self.profiles = [{"id": 9100 + n, "name": item[0], "scgi_url": item[1], "timeout_seconds": 10} for n, item in enumerate((source, target))]
        self.source, self.target = map(rtorrent.client_for, self.profiles)
        self.work = work
        self.old, self.new = work / "old", work / "new"
        for directory in (self.old, self.new):
            directory.mkdir(parents=True)

    def clean(self):
        for c in (self.source, self.target):
            for (h,) in c.call("d.multicall2", "", "main", "d.hash="):
                c.call("d.erase", h)

    def state(self, c, h):
        return read_states(c, [h])[h]

    def add(self, name, *commands, multi=False, start=True, root=None, **options):
        raw, h = live.make_torrent(self.old, name, multi=multi, **options)
        where = f"d.directory.set={self.old}"
        if root:
            (self.old / name).rename(self.old / root)
            where = f"d.directory_base.set=\"{self.old / root}\""
        self.source.call("load.raw_start", "", Binary(raw), where, *commands)
        write = options.get("write", True)
        assert live.wait_for(lambda: (s := self.state(self.source, h)) and s["active"] and not s["hashing"] and bool(s["complete"]) == write)
        if not start:
            self.source.multicall([("d.stop", h), ("d.close", h)])
        return h

    def run(self, hashes, checkpoint=None, resume_state=None, **payload):
        return transfer.transfer_profile(*self.profiles, hashes, {"post_action": "current", **payload}, checkpoint, resume_state)


@pytest.fixture(params=PAIRS, ids=lambda pair: f"{pair[0][0]}-{pair[1][0]}")
def pair(request):
    source, target = request.param
    work = source[2].parent / "transfer"
    shutil.rmtree(work, ignore_errors=True)
    item = Pair(source, target, work)
    item.clean()
    yield item
    item.clean()
    shutil.rmtree(work, ignore_errors=True)


def test_data_is_not_read_again_and_settings_survive(pair):
    h = pair.add("keep", "d.custom1.set=films", "d.custom.set=mine,\"a, b\"", "d.priority.set=3", multi=True)
    pair.source.call("f.priority.set", f"{h}:f1", 2)
    # Changed data with an unchanged date shows whether somebody read it.
    path = pair.old / "keep" / "a.bin"
    stat, data = path.stat(), bytearray(path.read_bytes())
    data[1000] ^= 1
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = pair.run([h])
    assert result["count"] == 1, result
    state = pair.state(pair.target, h)
    assert state["complete"] and state["active"] and state["label"] == "films", (result, state)
    assert pair.target.call("d.custom", h, "mine") == "a, b"
    assert pair.target.call("d.priority", h) == 3
    assert pair.target.call("f.priority", f"{h}:f1") == 2
    assert pair.target.call("d.directory", h) == str(pair.old / "keep")
    assert pair.state(pair.source, h) is None


def test_changed_file_is_checked(pair):
    h = pair.add("changed")
    pair.source.multicall([("d.stop", h), ("d.close", h)])
    path = pair.old / "changed"
    data = bytearray(path.read_bytes())
    data[1000] ^= 1
    path.write_bytes(data)
    os.utime(path, (1, 1))
    pair.run([h], post_action="start")
    assert live.wait_for(lambda: (s := pair.state(pair.target, h)) and s["active"] and not s["hashing"])
    assert not pair.state(pair.target, h)["complete"]


def test_states_are_kept(pair):
    running, stopped, paused = pair.add("running"), pair.add("stopped", start=False), pair.add("paused")
    rtorrent.pause_hash(pair.source, paused)
    empty = pair.add("empty", write=False)
    assert pair.run([running, stopped, paused, empty])["count"] == 4
    assert [pair.state(pair.target, h)["status"] for h in (running, stopped, paused, empty)] == ["Seeding", "Stopped", "Paused", "Downloading"]


def test_data_moves_with_the_torrent(pair):
    single = pair.add("single")
    renamed = pair.add("renamed", multi=True, root="other name")
    result = pair.run([single, renamed], move_data=True, target_path=str(pair.new))
    assert result["count"] == 2, result
    assert (pair.new / "single").is_file() and (pair.new / "other name" / "a.bin").is_file()
    assert not any(pair.old.iterdir())
    assert pair.target.call("d.directory", renamed) == str(pair.new / "other name")
    assert all(pair.state(pair.target, h)["status"] == "Seeding" for h in (single, renamed))


def test_torrent_known_to_the_target_is_left_alone(pair):
    h = pair.add("both")
    pair.target.call("load.raw", "", Binary(live.make_torrent(pair.old, "both", write=False)[0]), f"d.directory.set={pair.new}")
    assert live.wait_for(lambda: pair.state(pair.target, h))
    result = pair.run([h], move_data=True, target_path=str(pair.new))
    assert result["count"] == 0 and "already has" in result["errors"][0]["error"]
    assert pair.state(pair.source, h)["status"] == "Seeding" and (pair.old / "both").exists()


def test_shared_data_and_existing_destination_are_not_moved(pair):
    first = pair.add("shared", multi=True)
    raw, second = live.make_torrent(pair.old, "shared", multi=True, files=["sub/b.bin", "a.bin"], write=False)
    pair.source.call("load.raw", "", Binary(raw), f"d.directory.set={pair.old}")
    assert live.wait_for(lambda: pair.state(pair.source, second))
    taken = pair.add("taken")
    (pair.new / "taken").write_text("mine")
    result = pair.run([first, taken], move_data=True, target_path=str(pair.new))
    assert result["count"] == 0
    assert "shared" in result["results"][0]["error"] and "already exists" in result["results"][1]["error"]
    assert all(pair.state(pair.source, h)["status"] == "Seeding" for h in (first, taken))
    assert (pair.new / "taken").read_text() == "mine"


def test_rejected_torrent_goes_back_to_work(pair, monkeypatch):
    kept, moved = pair.add("kept"), pair.add("moved")
    monkeypatch.setattr(transfer, "_LOAD_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(transfer, "_with_resume", lambda *_args: b"not a torrent")
    assert pair.run([kept])["count"] == 0
    assert pair.run([moved], move_data=True, target_path=str(pair.new))["count"] == 0
    assert live.wait_for(lambda: all(pair.state(pair.source, h)["status"] == "Seeding" for h in (kept, moved)))
    assert pair.source.call("d.directory", moved) == str(pair.new)


@pytest.mark.parametrize("step", ["_load", "_start", "_erase"])
def test_interrupted_job_continues(pair, monkeypatch, step):
    h, stopped = pair.add("again"), pair.add("again stopped", start=False)
    states = []
    original = getattr(transfer._Transfer, step)

    def broken(self, entries):
        original(self, entries)
        raise rtorrent.RtorrentUnavailableError("gone", ambiguous=True)

    monkeypatch.setattr(transfer._Transfer, step, broken)
    with pytest.raises(rtorrent.RtorrentUnavailableError):
        pair.run([h, stopped], lambda state, *_: states.append({**state, "pre_states": dict(state["pre_states"])}))
    monkeypatch.setattr(transfer._Transfer, step, original)
    # The oldest checkpoint is the worst case: nothing after it reached the database.
    result = pair.run([h, stopped], resume_state={"pre_states": states[0]["pre_states"]})
    assert result["count"] == 2, result
    assert pair.state(pair.target, h)["status"] == "Seeding" and pair.state(pair.target, stopped)["status"] == "Stopped"
    assert pair.state(pair.source, h) is None and pair.state(pair.source, stopped) is None
