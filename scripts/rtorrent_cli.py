"""Small XML-RPC client for rTorrent over SCGI, used by the scripts in this directory."""
from __future__ import annotations

import socket
import xmlrpc.client
from urllib.parse import urlparse


class SCGITransport(xmlrpc.client.Transport):
    def __init__(self, host: str, port: int, timeout: int = 15):
        super().__init__()
        self.host = host
        self.port = port
        self.timeout = timeout

    def request(self, host: str, handler: str, request_body: bytes, verbose: bool = False):
        # Note: Match pyTorrent's SCGI envelope and accept both CRLF and LF response headers so rTorrent/proxy variants yield a clean XML-RPC body.
        body = request_body.encode("utf-8") if isinstance(request_body, str) else request_body
        rpc_path = handler or "/RPC2"

        headers = {
            "CONTENT_LENGTH": str(len(body)),
            "SCGI": "1",
            "REQUEST_METHOD": "POST",
            "REQUEST_URI": rpc_path,
            "SCRIPT_NAME": rpc_path,
            "SERVER_PROTOCOL": "HTTP/1.1",
            "CONTENT_TYPE": "text/xml",
        }

        header_bytes = b""
        for key, value in headers.items():
            header_bytes += key.encode("utf-8") + b"\x00" + value.encode("utf-8") + b"\x00"

        packet = str(len(header_bytes)).encode("ascii") + b":" + header_bytes + b"," + body

        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.sendall(packet)
            response = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                response += chunk

        if b"\r\n\r\n" in response:
            response = response.split(b"\r\n\r\n", 1)[1]
        elif b"\n\n" in response:
            response = response.split(b"\n\n", 1)[1]
        response = response.strip()
        if not response:
            raise ConnectionError("Empty response body from rTorrent SCGI")
        if not response.startswith(b"<"):
            first_line = response.splitlines()[0][:160].decode("utf-8", errors="replace")
            raise ConnectionError(f"Invalid XML-RPC response from rTorrent SCGI: {first_line}")

        return self.parse_response_bytes(response)

    def parse_response_bytes(self, data: bytes):
        p, u = self.getparser()
        p.feed(data)
        p.close()
        return u.close()


def make_rpc_client(url: str, timeout: int):
    parsed = urlparse(url)

    if parsed.scheme == "scgi":
        if not parsed.hostname:
            raise ValueError("SCGI URL must include a host, e.g. scgi://127.0.0.1:5000")
        transport = SCGITransport(parsed.hostname, parsed.port or 5000, timeout=timeout)
        # Note: Preserve the SCGI route from the saved profile URL; proxies may expose rTorrent below paths other than /RPC2.
        rpc_path = parsed.path or "/RPC2"
        return xmlrpc.client.ServerProxy(
            f"http://rtorrent{rpc_path}",
            transport=transport,
            allow_none=True,
        )

    return xmlrpc.client.ServerProxy(url, allow_none=True)
