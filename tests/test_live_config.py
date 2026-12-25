"""rTorrent settings on real instances."""
import time
import xmlrpc.client
from pathlib import Path

import pytest

from live import make_torrent, targets, wait_for
from pytorrent.services import rtorrent
from pytorrent import db

TARGETS = targets()


@pytest.fixture(params=TARGETS, ids=[item[0] for item in TARGETS])
def profile(request):
    db.init_db()
    _name, url, _directory = request.param
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO rtorrent_profiles(id,user_id,name,scgi_url,created_at,updated_at) VALUES(1,1,'test',?,?,?)", (url, db.utcnow(), db.utcnow()))
        conn.execute("DELETE FROM rtorrent_config_overrides")
    return {"id": 1, "user_id": 1, "scgi_url": url, "timeout_seconds": 5, "name": "test"}


def test_every_setting_can_be_read(profile):
    fields = {item["key"]: item for item in rtorrent.get_config(profile)["fields"]}
    missing = {key for key, item in fields.items() if not item["ok"]}
    # Only the newest versions report the encryption flags.
    assert missing <= {"protocol.encryption.set"}
    assert fields["network.port_range"]["value"].count("-") == 1
    assert fields["dht.mode"]["value"] and fields["system.umask"]["value"]


def test_settings_are_written_and_restored(profile):
    values = {"throttle.max_peers.normal": "77", "trackers.numwant": "64", "protocol.encryption.set": "allow_incoming,try_outgoing", "pieces.hash.on_completion": False}
    # A failed run before this one may have left the tested values.
    assert rtorrent.set_config(profile, {"throttle.max_peers.normal": "100", "trackers.numwant": "80"})
    with db.connect() as conn:
        conn.execute("DELETE FROM rtorrent_config_overrides")
    before = {item["key"]: item["value"] for item in rtorrent.get_config(profile)["fields"]}
    result = rtorrent.set_config(profile, values)
    assert result["stored"]
    assert result["ok"], result
    after = {item["key"]: item for item in rtorrent.get_config(profile)["fields"]}
    assert after["throttle.max_peers.normal"]["value"] == "77"
    assert after["trackers.numwant"]["value"] == "64"
    assert rtorrent.set_config(profile, {key: before[key] for key in ("throttle.max_peers.normal", "trackers.numwant")})["ok"]
    assert rtorrent.saved_config_overrides(1).keys() == {"protocol.encryption.set"}


def test_ignored_change_is_reported(profile):
    result = rtorrent.set_config(profile, {"network.http.max_open": "48"})
    value = rtorrent.get_config(profile)["fields"]
    current = next(item["value"] for item in value if item["key"] == "network.http.max_open")
    assert result["ok"] == (current == "48")
    assert ("network.http.max_open" in rtorrent.saved_config_overrides(1)) == result["ok"]
    if result["ok"]:
        rtorrent.set_config(profile, {"network.http.max_open": "32"})


def test_invalid_value_changes_nothing(profile):
    with pytest.raises(ValueError):
        rtorrent.set_config(profile, {"throttle.max_peers.normal": "88", "trackers.numwant": "many"})
    with pytest.raises(ValueError):
        rtorrent.generate_config_text({"directory.default": "/data\nexecute = rm"}, profile)
    fields = {item["key"]: item["value"] for item in rtorrent.get_config(profile)["fields"]}
    assert fields["throttle.max_peers.normal"] != "88"


def test_generated_text_uses_the_names_of_this_version(profile):
    text = rtorrent.generate_config_text({"network.port_range": "50000-50000", "directory.default": "/my data"}, profile)
    names = set(rtorrent.client_for(profile).call("system.listMethods"))
    assert text.splitlines()[0].split(" = ")[0] in names
    assert '"/my data"' in text


def test_status_of_the_footer(profile):
    status = rtorrent.system_status(profile, [], include_disk=False)
    assert status["version"] and status["listen_port"] and status["max_open_http"] and status["rtorrent_time"]


def test_suggested_configurations_are_accepted_and_undone(profile):
    before = {item["key"]: item["value"] for item in rtorrent.get_config(profile)["fields"] if item["ok"]}
    suggestions = rtorrent.suggestions(profile, 5000)
    assert suggestions["machine"]["known"] and suggestions["machine"]["file_limit"] and suggestions["machine"]["memory"]
    for index, preset in enumerate(suggestions["presets"]):
        changes = rtorrent.suggestions(profile, 5000)["presets"][index]["changes"]
        result = rtorrent.set_config(profile, {item["key"]: item["suggested"] for item in changes})
        assert result["ok"], (preset["id"], result["errors"])
        assert rtorrent.suggestions(profile, 5000)["presets"][index]["changes"] == []
    saved = [key for key in rtorrent.saved_config_overrides(1)]
    assert rtorrent.set_config(profile, {key: before[key] for key in saved}, clear_keys=saved)["ok"]
    assert {item["key"]: item["value"] for item in rtorrent.get_config(profile)["fields"] if item["ok"]} == before


def test_session_save_interval_runs_and_replaces_the_old_one(profile, monkeypatch):
    from pytorrent.services.rtorrent import config
    directory = next(item[2] for item in TARGETS if item[1] == profile["scgi_url"])
    client = rtorrent.client_for(profile)
    session = Path(client.call("session.path"))
    data, torrent_hash = make_torrent(directory, "session-save.bin", 262144)
    client.call("load.raw", "", xmlrpc.client.Binary(data))
    state = session / f"{torrent_hash}.torrent.rtorrent"
    assert wait_for(state.exists)
    try:
        assert not isinstance(config._set_session_save(client, "2"), config.Fault)
        first = state.stat().st_mtime_ns
        assert wait_for(lambda: state.stat().st_mtime_ns != first, 10)
        # A longer interval replaces the short one instead of running next to it.
        assert rtorrent.set_config(profile, {config.SESSION_SAVE_KEY: "3600"})["ok"]
        time.sleep(1)
        second = state.stat().st_mtime_ns
        time.sleep(5)
        assert state.stat().st_mtime_ns == second
    finally:
        config._set_session_save(client, "0")
        client.call("d.erase", torrent_hash)
    with pytest.raises(ValueError):
        rtorrent.set_config(profile, {config.SESSION_SAVE_KEY: "5"})
