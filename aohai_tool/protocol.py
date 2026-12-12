"""HaiPower BLE framing used by the stock Aohai Wi-Fi/BLE logger (ESP32-C3).

Outer frame (big-endian):
    u16 len      bytes before the trailing CRC (= 8 + len(ciphertext))
    u8  0x00
    u8  0x01
    u16 len2     len(ciphertext) + 2
    u8  corr     correlation id echoed in the reply
    u8  func     0x17 Modbus passthrough, 0x18 set logger params, 0x19 query logger params, ...
    ..  AES-128-CBC(ciphertext), zero padded, at least 32 bytes
    u16 crc16    Modbus CRC over everything before it, stored big-endian

Plaintext = logger name (as advertised, e.g. "WF12345678") + function specific body.
For func 0x17 the body is u16 length + raw Modbus RTU frame (CRC little-endian, as on the wire).
"""
from __future__ import annotations

import struct

from Crypto.Cipher import AES

KEY = b"aohai03_aes16key"
IV = b"aohai03_aes16Ivs"

FUNC_MODBUS = 0x17
FUNC_SET_PARAMS = 0x18
FUNC_GET_PARAMS = 0x19


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _pad(n: int) -> int:
    return max((n + 15) // 16 * 16, 32)


def encrypt(plain: bytes) -> bytes:
    plain += b"\0" * (_pad(len(plain)) - len(plain))
    return AES.new(KEY, AES.MODE_CBC, IV).encrypt(plain)


def decrypt(ct: bytes) -> bytes:
    return AES.new(KEY, AES.MODE_CBC, IV).decrypt(ct)


def build_frame(logger: bytes, func: int, body: bytes, corr: int) -> bytes:
    ct = encrypt(logger + body)
    frame = struct.pack(">HBBHBB", 8 + len(ct), 0, 1, len(ct) + 2, corr & 0xFF, func) + ct
    return frame + struct.pack(">H", crc16(frame))


def parse_frame(logger: bytes, frame: bytes) -> tuple[int, int, bytes]:
    """Return (corr, func, body) where body is the plaintext after the logger name."""
    if len(frame) < 10:
        raise ValueError("short frame")
    n = struct.unpack(">H", frame[:2])[0]
    if len(frame) < n + 2:
        raise ValueError("truncated frame")
    frame = frame[: n + 2]
    if len(frame) < 8 + 16 + 2 or (len(frame) - 10) % 16:
        raise ValueError("bad ciphertext length")
    if struct.unpack(">H", frame[-2:])[0] != crc16(frame[:-2]):
        raise ValueError("outer CRC")
    plain = decrypt(frame[8:-2])
    if not plain.startswith(logger):
        raise ValueError("reply is for another logger")
    return frame[6], frame[7], plain[len(logger):]


# ---- Modbus RTU helpers (function 0x17 body) -------------------------------------------------

def rtu(slave: int, pdu: bytes) -> bytes:
    f = bytes([slave]) + pdu
    return f + struct.pack("<H", crc16(f))


def modbus_body(frame: bytes) -> bytes:
    return struct.pack(">H", len(frame)) + frame


def read_pdu(holding: bool, start: int, count: int) -> bytes:
    return struct.pack(">BHH", 0x03 if holding else 0x04, start, count)


def write_single_pdu(addr: int, value: int) -> bytes:
    return struct.pack(">BHH", 0x06, addr, value & 0xFFFF)


def write_multi_pdu(addr: int, values: list[int]) -> bytes:
    return struct.pack(">BHHB", 0x10, addr, len(values), 2 * len(values)) + b"".join(
        struct.pack(">H", v & 0xFFFF) for v in values)


class ModbusError(Exception):
    """Modbus exception reply; `code` is the exception code (1 = illegal function / busy during an update)."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def parse_modbus_reply(body: bytes) -> bytes:
    """Body of a func 0x17 reply -> Modbus PDU without slave byte and CRC."""
    n = struct.unpack(">H", body[:2])[0]
    f = body[2:2 + n]
    if len(f) < 5 or struct.unpack("<H", f[-2:])[0] != crc16(f[:-2]):
        raise ValueError("inner CRC")
    if f[1] & 0x80:
        raise ModbusError(f"Modbus exception {f[2]} for function 0x{f[1] & 0x7F:02x}", f[2])
    return f[1:-2]


# ---- logger parameters (func 0x18 set / 0x19 get) ---------------------------------------------
# Logger parameter tags (logger firmware V1.0.1.2); see docs/PROTOCOL.md.
LOGGER_PARAMS = {
    0x08: "serial", 0x0C: "dns1", 0x0E: "ip", 0x10: "mac", 0x11: "server", 0x12: "server_port",
    0x13: "server_backup", 0x15: "version", 0x16: "hw_version", 0x19: "netmask", 0x1A: "gateway",
    0x1D: "dns2", 0x1E: "timezone", 0x1F: "time", 0x20: "reboot", 0x21: "clear_archive",
    0x23: "factory_reset", 0x24: "inverter_upgrade_flag", 0x2C: "inverter_fw_type", 0x38: "wifi_ssid",
    0x39: "wifi_password", 0x3D: "sdk", 0x4E: "region_server", 0x4F: "region_port", 0x50: "upgrade",
}
PARAM_BY_NAME = {v: k for k, v in LOGGER_PARAMS.items()}
# Never sent by `aohai logger set`.
RESERVED_PARAMS = {0x50: "reserved for `aohai flash`"}
# Writing these changes the logger's identity or connectivity, wipes data or touches the inverter-update
# state: `aohai logger set` asks for --force.
FORCE_PARAMS = {0x08, 0x11, 0x12, 0x13, 0x21, 0x23, 0x24, 0x38, 0x39, 0x4E, 0x4F}
# Everything the CLI warns about (the above + reboot).
DANGEROUS_PARAMS = FORCE_PARAMS | {0x20} | set(RESERVED_PARAMS)


def get_params_body(tags: list[int]) -> bytes:
    return struct.pack(">H", len(tags)) + b"".join(struct.pack(">H", t) for t in tags)


def set_params_body(items: list[tuple[int, bytes]]) -> bytes:
    body = struct.pack(">HH", len(items), 0) + b"".join(
        struct.pack(">HH", t, len(v)) + v for t, v in items)
    if 8 + 10 + len(body) > 256:
        raise ValueError("all TLVs must fit in the first 256 bytes of the frame")
    return body


def parse_params_reply(body: bytes) -> dict[int, bytes]:
    k = struct.unpack(">H", body[:2])[0]
    off, out = 3, {}
    for _ in range(k):
        if off + 4 > len(body):
            break
        t, n = struct.unpack(">HH", body[off:off + 4])
        out[t] = body[off + 4:off + 4 + n]
        off += 4 + n
    return out
