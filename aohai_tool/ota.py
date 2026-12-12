"""Firmware update started over BLE (logger parameter 0x50); the logger downloads the file itself over Wi-Fi.

Value of tag 0x50:  c "#type0" K "#" URL
  K = 1 logger self-OTA (c must be '1': with c = '2'/'3' the file is only stored, never installed)
  K = 2 inverter DSP (.hex), K = 3 inverter ARM (.bin), K = 4 download only
The download uses HTTP Range requests (bytes=0-19 for the header, then bytes=20-), so a plain
`python -m http.server` does not work; RangeServer below does. Files are served with their 20-byte header.
"""
from __future__ import annotations

import http.server
import re
import socket
import threading
from urllib.parse import quote, unquote

K_LOGGER, K_DSP, K_ARM = 1, 2, 3
MAX_URL = 190  # all TLVs must fit in the first 256 bytes of the BLE frame


def upgrade_value(k: int, url: str) -> bytes:
    if len(url) > MAX_URL:
        raise ValueError(f"URL too long for the logger ({len(url)} > {MAX_URL} characters)")
    c = "1" if k == K_LOGGER else "2"
    return f"{c}#type0{k}#{url}".encode()


def local_ip_towards(ip: str | None) -> str:
    """Address of this computer on the interface that reaches `ip` (the logger)."""
    if not ip or ip == "0.0.0.0":
        raise OSError("the logger has no IP address (not connected to Wi-Fi)")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Range header -> (first, last) byte, None for the whole file. ValueError: not satisfiable (416)."""
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header or "")
    if not m or not (m[1] or m[2]):
        return None
    if not m[1]:                                    # suffix: the last N bytes
        if int(m[2]) == 0 or size == 0:
            raise ValueError("range")
        return max(0, size - int(m[2])), size - 1
    a = int(m[1])
    b = min(int(m[2]), size - 1) if m[2] else size - 1
    if a >= size or b < a:
        raise ValueError("range")
    return a, b


class RangeServer:
    """Serves one file image (bytes held in memory) with Range support in a background thread.

    It listens only on `host` (the address of this computer towards the logger) and counts the bytes sent.
    """

    def __init__(self, data: bytes, name: str, host: str, port: int = 0) -> None:
        self.data = bytes(data)
        self.name = name
        self.host = host
        self.size = len(self.data)
        self.sent = 0
        self.requests: list[str] = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                server.requests.append(f"{self.client_address[0]} {self.headers.get('Range', '-')}")
                if unquote(self.path.split("?")[0].lstrip("/")) != server.name:
                    self.send_error(404)
                    return
                try:
                    rng = parse_range(self.headers.get("Range"), server.size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{server.size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                a, b = rng or (0, server.size - 1)
                self.send_response(206 if rng else 200)
                if rng:
                    self.send_header("Content-Range", f"bytes {a}-{b}/{server.size}")
                self.send_header("Content-Length", str(b - a + 1))
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                for pos in range(a, b + 1, 65536):
                    chunk = server.data[pos:min(pos + 65536, b + 1)]
                    self.wfile.write(chunk)
                    server.sent = max(server.sent, pos + len(chunk))

        self.httpd = http.server.ThreadingHTTPServer((host, port), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def url(self) -> str:
        return f"http://{self.host}:{self.port}/{quote(self.name, safe='')}"

    def __enter__(self) -> "RangeServer":
        self.thread.start()
        return self

    def close(self) -> None:
        if self.thread.is_alive():
            self.httpd.shutdown()
        self.httpd.server_close()

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def progress(self) -> int:
        return int(100 * self.sent / self.size) if self.size else 0


def check_logger_image(data: bytes) -> None:
    payload = data[20:]
    if payload[:1] != b"\xe9":
        raise ValueError("not an ESP32 application image")
    if payload[0x120:0x122] != b"05":
        raise ValueError("logger model code at +0x120 is not '05': the logger would reject this file")
