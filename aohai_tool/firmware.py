"""Aohai upgrade files: 20-byte header + payload.

Header (big-endian): u32 0, u32 payload length, u32 CRC32(payload) (zlib/IEEE), 8 zero bytes.
No signature. Payload kinds:
  * logger  - ESP32-C3 application image (magic 0xE9), e.g. AA05_1012.bin
  * arm     - STM32 image mapped at 0x08000000 (bootloader area 0xFF, app vector table at +0x4000),
              e.g. UPG_ARM_ADBA04.bin (screen / system controller)
  * dsp     - Intel HEX text (TI C28x power stage), e.g. UPG_DSP_DAAA17.hex
"""
from __future__ import annotations

import hashlib
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path


@dataclass
class FirmwareInfo:
    path: str
    kind: str            # logger / arm / dsp / unknown
    version: str | None
    size: int
    crc_ok: bool
    length_ok: bool
    notes: list[str]

    @property
    def ok(self) -> bool:
        return self.crc_ok and self.length_ok and self.kind != "unknown"


def parse_header(data: bytes) -> tuple[int, int]:
    if len(data) < 20:
        raise ValueError("file shorter than the 20-byte header")
    z1, length, crc, z2 = struct.unpack(">IIIQ", data[:20])
    if z1 or z2:
        raise ValueError("not an Aohai upgrade file (header padding is not zero)")
    return length, crc


def make_header(payload: bytes) -> bytes:
    return struct.pack(">IIIQ", 0, len(payload), zlib.crc32(payload) & 0xFFFFFFFF, 0)


def inspect(path: str | Path, data: bytes | None = None) -> FirmwareInfo:
    """Check a file. Pass `data` to check bytes already read (path is then only used for the name)."""
    path = Path(path)
    if data is None:
        data = path.read_bytes()
    notes: list[str] = []
    length, crc = parse_header(data)
    payload = data[20:]
    length_ok = length == len(payload)
    crc_ok = length_ok and (zlib.crc32(payload) & 0xFFFFFFFF) == crc
    kind, version = "unknown", None
    # Some vendor files are wrapped twice: the payload starts with a second, identical-format header.
    if len(payload) > 20 and payload[:4] == b"\0\0\0\0" and payload[12:20] == b"\0" * 8:
        ilen, icrc = struct.unpack(">II", payload[4:12])
        if ilen == len(payload) - 20:
            inner_ok = (zlib.crc32(payload[20:]) & 0xFFFFFFFF) == icrc
            notes.append(f"double header: inner length OK, inner CRC32 {'OK' if inner_ok else 'BAD'}")
            payload = payload[20:]
    if payload[:1] == b"\xe9":
        kind = "logger"
        m = re.search(rb"V\d+\.\d+\.\d+\.\d+", payload[:0x4000])
        version = m.group().decode() if m else None
        m = re.search(rb"\d{8}_WiFi_[A-Za-z0-9_]+", payload[:0x200])
        if m:
            notes.append(f"build {m.group().decode()}")
    elif payload[:1] == b":":
        kind = "dsp"
    elif payload[:0x4000].count(b"\xff") > 0x3F00 and len(payload) > 0x4008:
        sp, reset = struct.unpack("<II", payload[0x4000:0x4008])
        if sp >> 24 == 0x20 and reset >> 24 == 0x08:
            kind = "arm"
            notes.append(f"vector table @0x08004000 SP=0x{sp:08x} Reset=0x{reset:08x}")
    m = re.search(r"(?:UPG_(?:ARM|DSP)_)?([A-Z]{4}\d{2,4})", path.stem)
    if version is None and m:
        version = m.group(1)
    if kind == "logger" and version is None:
        m = re.match(r"([A-Z]{2}\d{2}_\d{4})", path.stem)
        version = m.group(1) if m else None
    return FirmwareInfo(str(path), kind, version, len(data), crc_ok, length_ok, notes)


def sha256(src: str | Path | bytes) -> str:
    return hashlib.sha256(src if isinstance(src, bytes) else Path(src).read_bytes()).hexdigest()


def official(src: str | Path | bytes, catalog: list[dict]) -> dict | None:
    h = sha256(src)
    return next((r for r in catalog if r.get("sha256") == h), None)


def pack(payload_path: str | Path, out_path: str | Path) -> FirmwareInfo:
    """Wrap a raw payload (ARM image at 0x08000000, DSP Intel HEX or ESP32 image) in the 20-byte header."""
    payload = Path(payload_path).read_bytes()
    try:
        parse_header(payload)
        raise ValueError("input already has an Aohai header")
    except ValueError as e:
        if "already" in str(e):
            raise
    Path(out_path).write_bytes(make_header(payload) + payload)
    return inspect(out_path)
