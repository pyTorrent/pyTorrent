"""State changes against a real rTorrent, see live.py."""
import shutil
import uuid

import pytest

from live import make_torrent, targets, wait_for
from pytorrent.services import rtorrent
from pytorrent.services.rtorrent import state as st
from pytorrent.services.smart_queue import _start_guard, is_waiting_download

pytestmark = pytest.mark.skipif(not targets(), reason="PYTORRENT_TEST_SCGI is not set")


@pytest.fixture(params=targets(), ids=lambda item: item[0])
def rt(request):
    name, url, directory = request.param
    root = directory / uuid.uuid4().hex[:8]
    root.mkdir(parents=True)

    class Env:
        profile = {"id": 1, "name": name, "scgi_url": url, "timeout_seconds": 5}
        client = rtorrent.client_for(profile)
        dir = root
        hashes = []

        def add(self, name="data.bin", start=True, complete=True, **kwargs):
            data, h = make_torrent(root, f"{uuid.uuid4().hex[:6]}-{name}", write=complete, **kwargs)
            result = rtorrent.add_torrent_raw(self.profile, data, start, str(root), "")
            assert result["ok"], result
            self.hashes.append(h)
            wait_for(lambda: not self.state(h)["hashing"])
            if start:
                assert wait_for(lambda: self.state(h)["active"])
            return h

        def state(self, h):
            return st.read_state(self.client, h)

        def row(self, h):
            return next(row for row in rtorrent.list_torrents(self.profile) if row["hash"] == h)

        def poll(self):
            rows = rtorrent.list_torrents(self.profile)
            return rtorrent.apply_post_check_policy(self.profile, rows)

        def settle(self, h):
            def finished():
                self.poll()
                state = self.state(h)
                return not state["hashing"] and not state["after_check"]
            assert wait_for(finished)
            return self.state(h)

        def do(self, name, *hashes, **payload):
            return rtorrent.action(self.profile, list(hashes), name, payload)

    env = Env()
    env.hashes = []
    yield env
    for h in env.hashes:
        try:
            st.wait_until_checked(env.client, h)
            env.client.call("d.erase", h)
        except Exception:
            pass
    shutil.rmtree(root, ignore_errors=True)


def test_start_pause_resume_stop(rt):
    h = rt.add()
    assert rt.row(h)["status"] == "Seeding"
    assert rt.do("pause", h)["count"] == 1
    assert rt.row(h)["status"] == "Paused" and rt.row(h)["paused"]
    # "Start" has to work for a paused torrent too; plain d.start would be ignored.
    assert rt.do("start", h)["count"] == 1
    assert rt.row(h)["status"] == "Seeding"
    rt.do("pause", h)
    rt.do("resume", h)
    assert rt.row(h)["status"] == "Seeding"
    rt.do("stop", h)
    assert rt.row(h)["status"] == "Stopped"
    assert rt.do("pause", h)["results"][0]["skipped"] == "already_stopped"
    assert rt.do("resume", h)["count"] == 1
    state = rt.state(h)
    assert state["state"] == 1 and state["active"] == 1


def test_pause_made_outside_pytorrent_is_visible(rt):
    h = rt.add()
    rt.client.call("d.pause", h)
    assert rt.row(h)["status"] == "Paused"


def test_recheck_restores_previous_state(rt):
    running, paused, stopped = rt.add("run"), rt.add("pause"), rt.add("stop")
    rt.do("pause", paused)
    rt.do("stop", stopped)
    assert rt.do("recheck", running, paused, stopped)["count"] == 3
    assert rt.settle(running)["status"] == "Seeding"
    assert rt.settle(paused)["status"] == "Paused"
    assert rt.settle(stopped)["status"] == "Stopped"


def test_recheck_of_unfinished_download_continues(rt):
    h = rt.add(complete=False)
    assert rt.row(h)["status"] == "Downloading"
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Downloading"


def test_recheck_finds_damage(rt):
    h = rt.add()
    path = rt.client.call("d.base_path", h)
    with open(path, "r+b") as handle:
        handle.seek(1024 * 1024)
        handle.write(b"x" * 1000)
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Missing data"
    row = rt.row(h)
    assert row["missing_data"] and row["label"] == "" and not is_waiting_download(row)
    # Smart Queue asks again right before the start; its guard has to refuse as well.
    assert st.start_many(rt.client, [h], guard=_start_guard)[h]["skipped"] == "missing_data"
    # Neither a stop nor another check hides the damage.
    rt.do("stop", h)
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Missing data"
    assert rt.do("start", h)["count"] == 1
    row = rt.row(h)
    assert row["status"] == "Downloading" and not row["missing_marker"]
    rt.do("stop", h)
    assert rt.row(h)["status"] == "Stopped"


def test_repaired_data_clears_the_mark(rt):
    h = rt.add()
    path = rt.client.call("d.base_path", h)
    with open(path, "r+b") as handle:
        original = handle.read(1000)
        handle.seek(0)
        handle.write(b"x" * 1000)
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Missing data"
    with open(path, "r+b") as handle:
        handle.write(original)
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Seeding"
    rt.poll()
    assert not rt.row(h)["missing_marker"]


def test_check_of_a_stopped_unfinished_torrent_changes_nothing(rt):
    h = rt.add(start=False, complete=False)
    assert rt.row(h)["status"] == "Stopped"
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Stopped"
    row = rt.row(h)
    assert row["label"] == "" and not row["missing_marker"] and is_waiting_download(row)


def test_label_of_older_versions_is_replaced(rt):
    h, seeding = rt.add(start=False, complete=False), rt.add()
    rt.client.call("d.custom1.set", h, "films, To download after check")
    rt.client.call("d.custom1.set", seeding, "To download after check")
    assert rt.row(h)["status"] == "Missing data" and rt.row(seeding)["status"] == "Seeding"
    rt.poll()
    row = rt.row(h)
    assert row["status"] == "Missing data" and row["label"] == "films" and row["missing_marker"] == "1"
    assert rt.row(seeding)["label"] == "" and not rt.row(seeding)["missing_marker"]


def test_existing_data_added_stopped_is_seeded_after_recheck(rt):
    h = rt.add(start=False)
    rt.do("recheck", h)
    assert rt.settle(h)["status"] == "Seeding"


def test_pause_and_stop_during_check(rt):
    h = rt.add(size=256 * 1024 * 1024)
    rt.do("recheck", h)
    if rt.state(h)["hashing"]:
        assert rt.do("pause", h)["results"][0].get("deferred") == "after_hash_check"
        assert rt.settle(h)["status"] == "Paused"
        assert rt.state(h)["hash_checked"]
    rt.do("resume", h)
    rt.do("recheck", h)
    assert rt.do("stop", h)["count"] == 1
    assert rt.settle(h)["status"] == "Stopped"
    assert rt.do("start", h)["count"] == 1
    assert wait_for(lambda: rt.state(h)["active"])


def test_remove_and_move_during_check(rt):
    """Old rTorrent versions freeze when a check is interrupted, so the job has to wait."""
    for _attempt in range(3):
        h = rt.add(size=64 * 1024 * 1024)
        rt.do("recheck", h)
        assert rt.do("move", h, path=str(rt.dir / f"m{_attempt}"), move_data=True)["ok"]
        rt.do("recheck", h)
        assert rt.do("remove", h, remove_data=True)["ok"]
        assert st.read_states(rt.client, [h])[h] is None


def test_pause_is_restored_after_rtorrent_restart(rt):
    h = rt.add()
    rt.do("pause", h)
    rt.client.call("d.custom.set", h, "py_manual_pause", "1:1")
    rt.client.call("d.resume", h)
    rt.poll()
    assert rt.row(h)["status"] == "Paused"
    # The same process: somebody resumed it in another client, so the marker goes away.
    rt.client.call("d.resume", h)
    rt.poll()
    assert rt.row(h)["status"] == "Seeding" and not rt.row(h)["pause_marker"]


def test_missing_torrent_does_not_stop_the_job(rt):
    h = rt.add()
    result = rt.do("stop", "0" * 40, h)
    assert result["ok"] and result["count"] == 1 and result["failed_count"] == 1
    assert rt.row(h)["status"] == "Stopped"


@pytest.mark.parametrize("folder", ["a,b;c", "quo\"te", "do$llar (x) {y}", "back\\slash", "zażółć 日本"])
def test_add_with_special_characters(rt, folder):
    data, h = make_torrent(rt.dir / folder, "x.bin")
    rt.hashes.append(h)
    result = rtorrent.add_torrent_raw(rt.profile, data, True, str(rt.dir / folder), f"label {folder.replace(',', '').replace(';', '')}")
    assert result["ok"], result
    assert rt.client.call("d.directory", h) == str(rt.dir / folder)
    assert rt.row(h)["label"].startswith("label")
    assert wait_for(lambda: rt.state(h)["complete"])


@pytest.mark.parametrize("multi", [False, True])
def test_move_keeps_state(rt, multi):
    running, paused, stopped = (rt.add(name, multi=multi) for name in ("run", "pause", "stop"))
    rt.do("pause", paused)
    rt.do("stop", stopped)
    target = rt.dir / "moved here"
    result = rt.do("move", running, paused, stopped, path=str(target), move_data=True)
    assert result["count"] == 3, result
    assert rt.settle(running)["status"] == "Seeding"
    assert rt.settle(paused)["status"] == "Paused"
    assert rt.settle(stopped)["status"] == "Stopped"
    assert len(list(target.iterdir())) == 3
    for h in (running, paused, stopped):
        assert rt.row(h)["complete"] and rt.row(h)["path"] == f"{target}/"


def test_move_does_not_overwrite(rt):
    h = rt.add()
    name = rt.client.call("d.name", h)
    target = rt.dir / "target"
    target.mkdir()
    (target / name).write_text("mine")
    result = rt.do("move", h, path=str(target), move_data=True)
    assert not result["ok"] and "already exists" in result["error"]
    assert (target / name).read_text() == "mine"
    assert rt.row(h)["status"] == "Seeding" and rt.row(h)["path"] == f"{rt.dir}/"


def test_move_directory_only_while_running(rt):
    h = rt.add()
    target = rt.dir / "elsewhere"
    target.mkdir()
    source = rt.client.call("d.base_path", h)
    shutil.copy(source, target)
    rt.do("move", h, path=str(target), move_data=False)
    assert wait_for(lambda: rt.state(h)["active"])
    assert rt.client.call("d.base_path", h).startswith(str(target))


def test_remove_with_data(rt):
    single, multi = rt.add("one"), rt.add("many", multi=True)
    paths = [rt.client.call("d.base_path", h) for h in (single, multi)]
    assert rt.do("remove", single, multi, remove_data=True)["count"] == 2
    from pathlib import Path
    assert not any(Path(path).exists() for path in paths)
    assert rt.dir.exists()


def test_remove_uses_the_current_directory_after_a_move(rt):
    h = rt.add()
    old = rt.client.call("d.base_path", h)
    rt.do("stop", h)
    rt.client.call("d.close", h)
    other = rt.dir / "other"
    other.mkdir()
    name = rt.client.call("d.name", h)
    shutil.copy(old, other / name)
    rt.client.call("d.directory.set", h, str(other))
    rt.do("remove", h, remove_data=True)
    from pathlib import Path
    assert Path(old).exists() and not (other / name).exists()


def test_remove_keeps_data_of_other_torrents(rt):
    pack = rt.add("pack", multi=True, files=["e1.bin", "e2.bin"])
    root = rt.dir / rt.client.call("d.name", pack)
    # A second torrent whose files live in the same directory.
    data, other = make_torrent(root, "extra.bin")
    rt.hashes.append(other)
    assert rtorrent.add_torrent_raw(rt.profile, data, True, str(root), "")["ok"]
    (root / "notes.txt").write_text("user file")
    result = rt.do("remove", pack, remove_data=True)["results"][0]
    assert result["ok"] and result["shared_data"]
    assert sorted(path.name for path in root.iterdir()) == ["extra.bin", "notes.txt"]


def test_redownload(rt):
    h = rt.add(multi=True)
    assert rt.do("recreate_files", h)["count"] == 1
    state = rt.settle(h)
    assert state["status"] == "Downloading" and not state["complete"]


def test_file_priorities_and_trackers(rt):
    h = rt.add(multi=True)
    result = rtorrent.set_file_priorities(rt.profile, h, [{"index": 0, "priority": 0}, {"index": 9, "priority": 1}, {"index": 1, "priority": 7}])
    assert result["updated"] == [{"index": 0, "priority": 0}] and len(result["errors"]) == 2
    rtorrent.tracker_action(rt.profile, h, "add", {"url": "http://127.0.0.1:2/announce"})
    assert [item["enabled"] for item in rtorrent.torrent_trackers(rt.profile, h)] == [True, True]
    rtorrent.tracker_action(rt.profile, h, "disable", {"index": 0})
    with pytest.raises(ValueError):
        rtorrent.tracker_action(rt.profile, h, "disable", {"index": 1})
    assert rtorrent.torrent_peers(rt.profile, h) == []
    assert len(rtorrent.torrent_download_zip_items(rt.profile, h)) == 2


def test_limits(rt):
    rtorrent.set_limits(rt.profile, 102400, 51200)
    assert rt.client.multicall([("throttle.global_down.max_rate",), ("throttle.global_up.max_rate",)]) == [102400, 51200]
    rtorrent.set_limits(rt.profile, 0, 0)


def test_rejects_unsafe_input(rt):
    for uri in ("/etc/passwd", "file:///etc/passwd", "magnet:?dn=x", "http://"):
        with pytest.raises(ValueError):
            rtorrent.add_magnet(rt.profile, uri)
    with pytest.raises(ValueError):
        rtorrent.add_torrent_raw(rt.profile, b"<html>not a torrent</html>", False, str(rt.dir))


def test_adding_twice_is_not_an_error(rt):
    data, h = make_torrent(rt.dir, "dup")
    rt.hashes.append(h)
    assert rtorrent.add_torrent_raw(rt.profile, data, False, str(rt.dir))["ok"]
    assert rtorrent.add_torrent_raw(rt.profile, data, False, str(rt.dir))["ok"]


@pytest.mark.parametrize("multi", [False, True])
def test_spaces_at_the_ends_of_a_name_belong_to_the_path(rt, multi):
    name = " data " if multi else "data.bin "
    prefix = uuid.uuid4().hex[:6]
    data, h = make_torrent(rt.dir / " in ", prefix + name if not multi else name, multi=multi)
    # The neighbour has the same name without the spaces and must never be touched.
    neighbour = rt.dir / "in" / (prefix + name if not multi else name).strip()
    neighbour.mkdir(parents=True)
    assert rtorrent.add_torrent_raw(rt.profile, data, True, str(rt.dir / " in "), "")["ok"]
    rt.hashes.append(h)
    assert wait_for(lambda: rt.state(h)["active"] and rt.state(h)["complete"])
    result = rt.do("move", h, path=str(rt.dir / "out"), move_data=True)["results"][0]
    moved = rt.dir / "out" / (prefix + name if not multi else name)
    assert result["ok"] and moved.exists(), result
    assert rt.settle(h)["complete"] == 1
    result = rt.do("remove", h, remove_data=True)["results"][0]
    assert result["ok"] and not moved.exists() and neighbour.is_dir(), result


def test_file_with_the_name_of_its_directory(rt):
    name = uuid.uuid4().hex
    data, h = make_torrent(rt.dir, name, multi=True, files=[name])
    assert rtorrent.add_torrent_raw(rt.profile, data, True, str(rt.dir), "")["ok"]
    rt.hashes.append(h)
    assert wait_for(lambda: rt.state(h)["complete"])
    assert rtorrent.torrent_download_file_info(rt.profile, h, 0)["remote_path"] == str(rt.dir / name / name)


def test_removing_many_reads_all_locations_once(rt, monkeypatch):
    from pytorrent.services.rtorrent import client
    hashes = [rt.add(f"many{index}") for index in range(4)]
    reads = []
    original = client.all_torrent_locations
    monkeypatch.setattr(client, "all_torrent_locations", lambda c: reads.append(1) or original(c))
    assert rt.do("remove", *hashes, remove_data=True)["count"] == 4
    assert len(reads) == 1 and not list(rt.dir.iterdir())


def test_added_torrent_is_noticed_while_others_are_removed(rt):
    from pytorrent.services.rtorrent.client import LocationIndex
    first = rt.add("first")
    index = LocationIndex(rt.client)
    assert first in {item.hash for item in index.all()}
    second = rt.add("second")
    assert second in {item.hash for item in index.all()}


def test_chunks(rt):
    h = rt.add(size=4 * 1024 * 1024)
    chunks = rtorrent.torrent_chunks(rt.profile, h)
    assert (chunks["size_chunks"], chunks["completed_chunks"], chunks["summary"]["complete"]) == (16, 16, 16)
    # One byte per piece, not one bit.
    assert len(rt.client.call("d.chunks_seen", h)) in {0, 32}
    from pytorrent.services.rtorrent.chunks import _seen_flags
    assert _seen_flags("0002000F", 5) == [0, 1, 0, 1, 0]


def test_labels_are_replaced_without_the_marks_of_the_queue(rt):
    h = rt.add()
    rt.client.call("d.custom1.set", h, "Old, Mark")
    assert rt.do("edit_labels", h, replace=["New"], keep=["Mark"])["count"] == 1
    assert rt.row(h)["label"] == "New, Mark"
