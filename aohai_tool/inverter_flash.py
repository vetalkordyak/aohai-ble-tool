"""Inverter (ARM / DSP) firmware transfer.

The logger normally does this itself after `logger param 0x50 = 2#type03#URL` (ARM) or `2#type02#URL` (DSP):
it downloads the file and sends it to the ARM over its serial link. `direct_transfer` below sends exactly
the same frames from this computer through the BLE Modbus passthrough (logger function 0x17), so no
Wi-Fi download is needed.

Sequence (slave 1):
  write holding 66 = 0x0001 (ARM .bin) / 0x0010 (DSP .hex)
  FC 0x17 cmd 2  u32 N            payload length (= header field; the 20-byte header itself is not sent)
  FC 0x17 cmd 3  u32 CRC32        payload CRC32 (= header field)
  FC 0x17 cmd 4  00 00            erase external flash; the ARM answers exception 1 while it is busy
  FC 0x17 cmd 5  u16 i + 1024 B   block i (last block shorter), stored at external flash offset i*1024
  FC 0x17 cmd 6  00 00            end
  replies: 17 <cmd> 00 02 00 00, for blocks 17 05 00 02 <i>
  holding 67: 0 while the ARM checks the CRC, then 100 (OK, the ARM restarts and installs), >= 200 error.
Nothing is installed unless the whole file arrived and its CRC32 matches: an interrupted transfer leaves
the running firmware untouched.
"""
from __future__ import annotations

import asyncio
import struct
import time
from collections.abc import Callable

from . import protocol as p

BLOCK = 1024
REG_TARGET, REG_PROGRESS = 66, 67
TARGET = {"arm": 0x0001, "dsp": 0x0010}
CMD_SIZE, CMD_CRC, CMD_ERASE, CMD_BLOCK, CMD_END = 2, 3, 4, 5, 6


class FlashError(RuntimeError):
    pass


def split(upg: bytes) -> tuple[bytes, int, int]:
    """Upgrade file -> (payload sent to the ARM, N, CRC32), exactly as the logger does it."""
    z1, n, c, z2 = struct.unpack(">IIIQ", upg[:20])
    payload = upg[20:]
    if z1 or z2 or n != len(payload):
        raise FlashError("bad file header")
    import zlib
    if zlib.crc32(payload) & 0xFFFFFFFF != c:
        raise FlashError("file CRC32 mismatch")
    return payload, n, c


def cmd_pdu(cmd: int, data: bytes) -> bytes:
    return struct.pack(">BBH", 0x17, cmd, len(data)) + data


def expected(cmd: int, data: bytes) -> bytes:
    return bytes([0x17, cmd, 0, 2]) + (data[:2] if cmd == CMD_BLOCK else b"\0\0")


async def _cmd(lg, cmd: int, data: bytes, tries: int = 5, busy_wait: float = 0.0) -> None:
    """Send one FC 0x17 command; retry on timeouts. busy_wait > 0: keep retrying while the ARM is busy."""
    pdu = cmd_pdu(cmd, data)
    want = expected(cmd, data)
    deadline = time.monotonic() + busy_wait
    attempt = 0
    while True:
        attempt += 1
        try:
            reply = await lg.modbus(pdu)
            if reply != want:
                raise FlashError(f"unexpected reply to command {cmd}: {reply.hex()}")
            return
        except p.ModbusError as e:
            if busy_wait and time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                continue
            raise FlashError(f"inverter refused command {cmd}: {e}") from e
        except (asyncio.TimeoutError, ValueError) as e:
            if attempt >= tries:
                raise FlashError(f"no valid answer to command {cmd} after {tries} tries ({e!r})") from e
            await asyncio.sleep(0.5)


async def direct_transfer(lg, upg: bytes, kind: str, report: Callable[[int, int], None] | None = None) -> None:
    payload, n, crc = split(upg)
    await lg.write(REG_TARGET, TARGET[kind])
    await _cmd(lg, CMD_SIZE, struct.pack(">I", n))
    await _cmd(lg, CMD_CRC, struct.pack(">I", crc))
    await _cmd(lg, CMD_ERASE, b"\0\0", busy_wait=180)
    total = (n + BLOCK - 1) // BLOCK
    for i in range(total):
        await _cmd(lg, CMD_BLOCK, struct.pack(">H", i) + payload[i * BLOCK:(i + 1) * BLOCK])
        if report:
            report(i + 1, total)
    await _cmd(lg, CMD_END, b"\0\0")


async def wait_result(lg, timeout: float = 180) -> int:
    """Poll holding 67 after `end`. Returns 100 on success; raises on an error code or timeout."""
    t0 = time.monotonic()
    last = None
    while time.monotonic() - t0 < timeout:
        try:
            v = (await lg.read(REG_PROGRESS, 1, holding=True))[0]
        except (asyncio.TimeoutError, ValueError, p.ModbusError):
            v = None
        if v != last and v is not None:
            print(f"  inverter status (reg 67) = {v}")
            last = v
        if v == 100:
            return v
        if v is not None and v >= 200:
            raise FlashError(f"inverter reported error {v} (file rejected; the old firmware keeps running)")
        await asyncio.sleep(2)
    raise FlashError("no final status from the inverter in time")
