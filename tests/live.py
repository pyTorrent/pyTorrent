"""Helpers for tests that need a real rTorrent.

Set PYTORRENT_TEST_SCGI to a comma separated list of ``name=scgi-url=directory``.
rTorrent must run on this machine and must not hold torrents you care about.
"""
import hashlib
import os
import time
from pathlib import Path


def targets():
    items = []
    for part in filter(None, os.environ.get("PYTORRENT_TEST_SCGI", "").split(",")):
        name, url, directory = part.split("=", 2)
        items.append((name, url, Path(directory)))
    return items


def bencode(value):
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:" % len(value) + value
    if isinstance(value, list):
        return b"l" + b"".join(map(bencode, value)) + b"e"
    return b"d" + b"".join(bencode(key) + bencode(value[key]) for key in sorted(value)) + b"e"


def make_torrent(directory: Path, name: str, size: int = 4 * 1024 * 1024, multi: bool = False, files=None, write: bool = True):
    """Create a payload below ``directory`` and return (torrent bytes, info hash)."""
    data = (hashlib.sha256(name.encode()).digest() * (size // 32 + 1))[:size]
    piece = 262144
    info = {"name": name, "piece length": piece, "pieces": b"".join(hashlib.sha1(data[i:i + piece]).digest() for i in range(0, size, piece))}
    if multi:
        names = files or ["a.bin", "sub/b.bin"]
        part = size // len(names)
        sizes = [part] * (len(names) - 1) + [size - part * (len(names) - 1)]
        info["files"] = [{"length": length, "path": item.split("/")} for item, length in zip(names, sizes)]
        offset = 0
        for item, length in zip(names, sizes):
            target = directory / name / item
            if write:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data[offset:offset + length])
            offset += length
    else:
        info["length"] = size
        if write:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / name).write_bytes(data)
    return bencode({"announce": "http://127.0.0.1:1/announce", "info": info}), hashlib.sha1(bencode(info)).hexdigest().upper()


def wait_for(check, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(0.1)
