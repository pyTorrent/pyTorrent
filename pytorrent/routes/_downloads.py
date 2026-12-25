"""Streaming of torrent data and exported .torrent files, shared by the API and the temporary links."""
from __future__ import annotations

import queue
import tempfile
import threading
import zipfile
from pathlib import Path
from urllib.parse import quote

from flask import Response, send_file, stream_with_context

from ..config import PYTORRENT_TMP_DIR
from ..services import rtorrent


def attachment_headers(download_name: str, content_type: str = "application/octet-stream", disposition: str = "attachment") -> dict:
    safe = Path(download_name or "download.bin").name or "download.bin"
    safe_disposition = "inline" if disposition == "inline" else "attachment"
    return {
        "Content-Type": content_type,
        "Content-Disposition": f"{safe_disposition}; filename*=UTF-8''{quote(safe)}",
        "X-Content-Type-Options": "nosniff",
    }


def send_torrent_data_file(profile: dict, item: dict, *, inline_pdf: bool = False) -> Response:
    """Stream one file of a torrent through rTorrent."""
    size = int(item.get("size") or 0)
    headers = attachment_headers(
        item.get("download_name") or "file.bin",
        "application/pdf" if inline_pdf else "application/octet-stream", "inline" if inline_pdf else "attachment",
    )
    if size > 0:
        headers["Content-Length"] = str(size)

    def generate():
        yield from rtorrent.iter_remote_file_chunks(profile, item["remote_path"], size=size or None)

    return Response(stream_with_context(generate()), headers=headers, direct_passthrough=True)


def _cleanup_staged_file(profile: dict, path: str, local: bool = False) -> None:
    if not local:
        rtorrent._remote_remove_staged(profile, path)
        if not str(path).startswith(str(PYTORRENT_TMP_DIR).rstrip("/") + "/pytorrent-download-"):
            return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _read_staged_file(profile: dict, path: str, local: bool = False) -> bytes:
    if local:
        return Path(path).read_bytes()
    return b"".join(bytes(chunk) for chunk in rtorrent.iter_remote_file_chunks(profile, path) if chunk)


def send_exported_torrent(profile: dict, torrent_hash: str) -> Response:
    """Export one .torrent file and send it."""
    item = rtorrent.export_torrent_file(profile, torrent_hash)
    local = bool(item.get("local"))
    try:
        data = _read_staged_file(profile, item["path"], local)
    finally:
        _cleanup_staged_file(profile, item["path"], local)
    headers = attachment_headers(item["download_name"], "application/x-bittorrent")
    headers["Content-Length"] = str(len(data))
    return Response(data, headers=headers)


def send_exported_torrents_zip(profile: dict, hashes: list[str]) -> Response:
    """Export many .torrent files into one archive."""
    PYTORRENT_TMP_DIR.mkdir(parents=True, exist_ok=True)
    archive_file = tempfile.NamedTemporaryFile(prefix="pytorrent-torrents-", suffix=".zip", delete=False, dir=str(PYTORRENT_TMP_DIR))
    archive_file.close()
    target = Path(archive_file.name)
    try:
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            used: set[str] = set()
            failed: list[str] = []
            for torrent_hash in hashes:
                try:
                    item = rtorrent.export_torrent_file(profile, torrent_hash)
                    local = bool(item.get("local"))
                    try:
                        data = _read_staged_file(profile, item["path"], local)
                    finally:
                        _cleanup_staged_file(profile, item["path"], local)
                except rtorrent.RtorrentUnavailableError:
                    raise
                except Exception as exc:
                    # One missing session file must not cost the user all the others.
                    failed.append(f"{torrent_hash}: {exc}")
                    continue
                archive.writestr(_unique_name(Path(item["download_name"]).name or f"{torrent_hash}.torrent", used), data)
            if failed and not used:
                raise ValueError(failed[0])
            if failed:
                archive.writestr("not-exported.txt", "\n".join(failed) + "\n")
        response = send_file(target, as_attachment=True, download_name="pytorrent-torrents.zip")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    response.call_on_close(lambda: target.unlink(missing_ok=True))
    return response


def _unique_name(name: str, used: set[str]) -> str:
    path = Path(name)
    candidate, counter = name, 2
    while candidate in used:
        candidate = str(path.with_name(f"{path.stem}-{counter}{path.suffix}"))
        counter += 1
    used.add(candidate)
    return candidate


def _safe_zip_name(name: str, fallback: str) -> str:
    parts = [part for part in str(name or fallback).replace("\\", "/").split("/") if part not in ("", ".", "..")]
    return "/".join(parts) or fallback


class _ClientGone(Exception):
    pass


class _ZipStream:
    """Hands the archive over from the thread that builds it to the thread that sends it."""

    def __init__(self) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=16)
        self._gone = threading.Event()

    def _put(self, item: bytes | None) -> None:
        while not self._gone.is_set():
            try:
                return self._queue.put(item, timeout=1.0)
            except queue.Full:
                continue
        raise _ClientGone()

    def write(self, data) -> int:
        payload = bytes(data)
        if payload:
            self._put(payload)
        return len(payload)

    def flush(self) -> None:
        return None

    def finish(self) -> None:
        try:
            self._put(None)
        except _ClientGone:
            pass

    def abandon(self) -> None:
        self._gone.set()

    def __iter__(self):
        while (chunk := self._queue.get()) is not None:
            yield chunk


def stream_torrent_data_zip(profile: dict, items: list[dict]):
    """Yield an uncompressed archive of torrent files without storing it anywhere."""
    stream = _ZipStream()
    errors: list[BaseException] = []

    def produce() -> None:
        try:
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                used: set[str] = set()
                for item in items:
                    size = int(item.get("size") or 0)
                    info = zipfile.ZipInfo(_unique_name(_safe_zip_name(str(item.get("path") or ""), f"file-{item.get('index', 0)}"), used))
                    info.file_size = size
                    with archive.open(info, "w", force_zip64=True) as target:
                        for chunk in rtorrent.iter_remote_file_chunks(profile, item["remote_path"], size=size or None):
                            target.write(chunk)
        except _ClientGone:
            pass
        except BaseException as exc:
            errors.append(exc)
        finally:
            stream.finish()

    threading.Thread(target=produce, name="pytorrent-zip-stream", daemon=True).start()
    try:
        yield from stream
    finally:
        # A closed browser tab must also end the thread that reads the data from rTorrent.
        stream.abandon()
    if errors:
        # Breaking the connection is the only way to tell the browser that the archive is incomplete.
        raise errors[0]


def send_torrent_data_zip(profile: dict, torrent_hash: str, items: list[dict]) -> Response:
    headers = attachment_headers(f"{str(torrent_hash)[:12]}-files.zip", "application/zip")
    return Response(stream_with_context(stream_torrent_data_zip(profile, items)), headers=headers, direct_passthrough=True)
