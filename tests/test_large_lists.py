"""The full torrent list: read once, compressed, and only from the cache when the web interface asks."""
import gzip
import json

import pytest

from pytorrent import create_app, socketio
from pytorrent.services import websocket
from pytorrent.services.torrent_cache import torrent_cache


@pytest.fixture
def app():
    return create_app()


def test_long_json_is_compressed_only_for_clients_that_accept_it(app):
    @app.get("/test-list/<int:count>")
    def rows(count):
        return {"rows": [{"name": f"torrent {n}"} for n in range(count)]}

    client = app.test_client()
    packed = client.get("/test-list/5000", headers={"Accept-Encoding": "gzip"})
    plain = client.get("/test-list/5000")
    short = client.get("/test-list/5", headers={"Accept-Encoding": "gzip"})
    assert packed.headers["Content-Encoding"] == "gzip" and len(packed.data) < len(plain.data) / 4
    assert json.loads(gzip.decompress(packed.data)) == plain.json
    assert "Content-Encoding" not in plain.headers and "Accept-Encoding" in plain.headers["Vary"]
    assert "Content-Encoding" not in short.headers


@pytest.mark.parametrize("options,sent", [(None, True), ({}, True), ({"snapshot": "http"}, False)])
def test_list_goes_over_the_socket_only_when_it_is_not_read_over_http(options, sent):
    assert websocket._reads_list_over_http(options) is not sent
