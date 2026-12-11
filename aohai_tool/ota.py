"""Firmware update started over BLE (logger parameter 0x50); the logger downloads the file itself over Wi-Fi.

Value of tag 0x50:  c "#type0" K "#" URL
  K = 1 logger self-OTA (c must be '1': with c = '2'/'3' the file is only stored, never installed)
  K = 2 inverter DSP (.hex), K = 3 inverter ARM (.bin), K = 4 download only
The download uses HTTP Range requests (bytes=0-19 for the header, then bytes=20-), so a plain
`python -m http.server` does not work; RangeServer below does. Files are served with their 20-byte header.
"""
from __future__ import annotations

import http.server
import os
import re
import socket
import threading
from pathlib import Path

K_LOGGER, K_DSP, K_ARM = 1, 2, 3
MAX_URL = 190  # all TLVs must fit in the first 256 bytes of the BLE frame


def upgrade_value(k: int, url: str) -> bytes:
    if len(url) > MAX_URL:
        raise ValueError(f"URL too long for the logger ({len(url)} > {MAX_URL} characters)")
    c = "1" if k == K_LOGGER else "2"
    return f"{c}#type0{k}#{url}".encode()


def local_ip_towards(ip: str | None) -> str:
    """Address of this computer on the interface that reaches `ip` (the logger)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip or "192.168.1.1", 9))
        return s.getsockname()[0]
    finally:
        s.close()


class RangeServer:
    """Serves one file with Range support in a background thread and counts the bytes sent."""

    def __init__(self, path: Path, host: str = "0.0.0.0", port: int = 0) -> None:
        self.path = Path(path)
        self.size = self.path.stat().st_size
        self.sent = 0
        self.requests: list[str] = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                server.requests.append(f"{self.client_address[0]} {self.headers.get('Range', '-')}")
                if self.path.lstrip("/") != server.path.name:
                    self.send_error(404)
                    return
                a, b = 0, server.size - 1
                m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                if m:
                    a = int(m[1])
                    b = min(int(m[2]), server.size - 1) if m[2] else server.size - 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{server.size}")
                else:
                    self.send_response(200)
                n = b - a + 1
                self.send_header("Content-Length", str(n))
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                with open(server.path, "rb") as f:
                    f.seek(a)
                    while n > 0:
                        chunk = f.read(min(65536, n))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        n -= len(chunk)
                        if a >= 20:
                            server.sent = max(server.sent, f.tell())

        self.httpd = http.server.ThreadingHTTPServer((host, port), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def url(self, ip: str) -> str:
        return f"http://{ip}:{self.port}/{self.path.name}"

    def __enter__(self) -> "RangeServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()

    @property
    def progress(self) -> int:
        return int(100 * self.sent / self.size) if self.size else 0


def check_logger_image(path: Path) -> None:
    payload = Path(path).read_bytes()[20:]
    if payload[:1] != b"\xe9":
        raise ValueError("not an ESP32 application image")
    if payload[0x120:0x122] != b"05":
        raise ValueError("logger model code at +0x120 is not '05': the logger would reject this file")
