"""Inverter (ARM / DSP) firmware transfer.

The logger normally does this itself after `logger param 0x50 = 2#type03#URL` (ARM) or `2#type02#URL` (DSP):
it downloads the file and sends it to the ARM over its serial link. `direct_transfer` below sends exactly
the same frames from this computer through the BLE Modbus passthrough (logger function 0x17), so no
Wi-Fi download is needed.

Sequence (slave 1):
  write holding 66 = 0x0001 (ARM .bin) / 0x0010 (DSP .hex)
  FC 0x17 cmd 2  u32 N            payload length (= header field; the 20-byte header itself is not sent)
  FC 0x17 cmd 3  u32 CRC32        payload CRC32 (= header field)
  FC 0x17 cmd 4  00 00            erase external flash; while busy the ARM answers exception 1 or nothing
  FC 0x17 cmd 5  u16 i + 1024 B   block i (last block shorter), stored at external flash offset i*1024;
                                  sending a block again is harmless
  FC 0x17 cmd 6  00 00            end (sent exactly once)
  replies: 17 <cmd> 00 02 00 00, for blocks 17 05 00 02 <i>
  holding 67: 90 when idle, 0 for a few seconds while the ARM checks the CRC, then 100 for a moment (OK)
  and the ARM restarts to install; >= 200 is an error (codes in ERRORS).
  For DSP the ARM then programs the power-stage processor and holding 67 counts 0..99 (percent) before 100.
The HaiPower app's "Local upgrade" sends this same sequence over Bluetooth (DSP .hex files first, then ARM)
and treats holding 67 the same way: < 100 progress, 100 done, 201..211 the errors below.
Nothing is installed unless the whole file arrived and its CRC32 matches: an interrupted transfer leaves
the running firmware untouched.
"""
from __future__ import annotations

import asyncio
import struct
import time
import zlib
from collections.abc import Callable

from . import protocol as p

BLOCK = 1024
REG_TARGET, REG_PROGRESS = 66, 67
TARGET = {"arm": 0x0001, "dsp": 0x0010}
CMD_SIZE, CMD_CRC, CMD_ERASE, CMD_BLOCK, CMD_END = 2, 3, 4, 5, 6
ERASE_WAIT = 300.0
ST_IDLE, ST_CHECKING, ST_OK, ST_ERROR = 90, 0, 100, 200


# holding 67 error codes, with the meaning the HaiPower app shows for them
ERRORS = {
    201: "file CRC error",
    202: "wrong file type / model",
    203: "could not stop normal communication",
    204: "bad file information",
    205: "update handshake failed",
    206: "erasing the chip failed",
    207: "sending the start address failed",
    208: "sending the update file failed",
    209: "sending the file CRC failed",
    210: "sending the update completion failed",
    211: "update timeout",
}


class FlashError(RuntimeError):
    pass


def describe(v: int) -> str:
    return f"error {v}: {ERRORS.get(v, 'unknown error')}"


def split(upg: bytes) -> tuple[bytes, int, int]:
    """Upgrade file -> (payload sent to the ARM, N, CRC32), exactly as the logger does it."""
    if len(upg) < 20:
        raise FlashError("bad file header")
    z1, n, c, z2 = struct.unpack(">IIIQ", upg[:20])
    payload = upg[20:]
    if z1 or z2 or n != len(payload):
        raise FlashError("bad file header")
    if zlib.crc32(payload) & 0xFFFFFFFF != c:
        raise FlashError("file CRC32 mismatch")
    return payload, n, c


def cmd_pdu(cmd: int, data: bytes) -> bytes:
    return struct.pack(">BBH", 0x17, cmd, len(data)) + data


def expected(cmd: int, data: bytes) -> bytes:
    return bytes([0x17, cmd, 0, 2]) + (data[:2] if cmd == CMD_BLOCK else b"\0\0")


async def _cmd(lg, cmd: int, data: bytes, tries: int = 5, busy_wait: float = 0.0) -> None:
    """Send one FC 0x17 command and check the reply.

    No answer / damaged answer: re-sent, up to `tries` times. Exception 1 to a block: the same block is
    re-sent (also counted in `tries`). busy_wait > 0 (erase): no answer and exception 1 both mean "busy",
    the command is repeated until it is answered or busy_wait seconds have passed.
    """
    pdu = cmd_pdu(cmd, data)
    want = expected(cmd, data)
    deadline = time.monotonic() + busy_wait
    fails = 0
    while True:
        try:
            reply = await lg.modbus(pdu)
        except p.ModbusError as e:
            if e.code != 1 or not (busy_wait or cmd == CMD_BLOCK):
                raise FlashError(f"inverter refused command {cmd}: {e}") from e
            err: Exception = e
        except (asyncio.TimeoutError, ValueError) as e:
            err = e
        else:
            if reply != want:
                raise FlashError(f"unexpected reply to command {cmd}: {reply.hex()}")
            return
        fails += 1
        if busy_wait:
            if time.monotonic() >= deadline:
                raise FlashError(f"inverter still busy {busy_wait:.0f} s after command {cmd} ({err!r})") from err
            await asyncio.sleep(1.0)
        else:
            if fails >= tries:
                raise FlashError(f"no valid answer to command {cmd} after {tries} tries ({err!r})") from err
            await asyncio.sleep(0.5)


async def _select_target(lg, kind: str, tries: int = 3) -> None:
    for attempt in range(1, tries + 1):
        try:
            await lg.write(REG_TARGET, TARGET[kind])
            return
        except p.ModbusError as e:
            raise FlashError(f"inverter refused the update target (register {REG_TARGET}): {e}") from e
        except (asyncio.TimeoutError, ValueError) as e:
            if attempt == tries:
                raise FlashError(f"could not select the update target (register {REG_TARGET}): {e!r}") from e
            await asyncio.sleep(0.5)


async def send_end(lg) -> None:
    """Send `end` exactly once. Whatever comes back (or does not), holding 67 tells the result: see wait_result."""
    try:
        await lg.modbus(cmd_pdu(CMD_END, b"\0\0"))
    except (asyncio.TimeoutError, ValueError, p.ModbusError):
        pass


async def direct_transfer(lg, upg: bytes, kind: str, report: Callable[[int, int], None] | None = None,
                          end: bool = True, erase_wait: float = ERASE_WAIT) -> None:
    payload, n, crc = split(upg)
    await _select_target(lg, kind)
    await _cmd(lg, CMD_SIZE, struct.pack(">I", n))
    await _cmd(lg, CMD_CRC, struct.pack(">I", crc))
    await _cmd(lg, CMD_ERASE, b"\0\0", busy_wait=erase_wait)
    total = (n + BLOCK - 1) // BLOCK
    for i in range(total):
        await _cmd(lg, CMD_BLOCK, struct.pack(">H", i) + payload[i * BLOCK:(i + 1) * BLOCK])
        if report:
            report(i + 1, total)
    if end:
        await send_end(lg)


async def wait_result(lg, timeout: float | None = None, quiet: float | None = None, pause: float = 0.3,
                      kind: str = "arm") -> str:
    """Poll holding 67 right after `end`.

    "ok"       100 was seen: the ARM accepted the file and restarts (ARM) or finished programming the DSP.
    "unknown"  no 100 and no error code: the ARM stopped answering, reads 90 again or never showed a result.
               100 may be visible only for a moment, so the inverter is probably restarting to install the
               file: do NOT power it off; compare the firmware versions afterwards.
    Raises FlashError only for an error code (>= 200): the file was rejected, the old firmware keeps running.

    ARM: 0 while the CRC is checked (a few seconds), then 100 and a restart.
    DSP: after the CRC check the ARM programs the DSP and reports 1..99 % on the way, so 90 is not "idle"
    there and the wait is much longer.
    """
    dsp = kind == "dsp"
    timeout = timeout if timeout is not None else (1200.0 if dsp else 90.0)
    quiet = quiet if quiet is not None else (60.0 if dsp else 8.0)
    old = getattr(lg, "timeout", None)
    if old is not None:
        lg.timeout = min(old, 2.0)
    try:
        t0 = time.monotonic()
        last = checking_since = last_answer = None
        while time.monotonic() - t0 < timeout:
            try:
                v = (await lg.read(REG_PROGRESS, 1, holding=True))[0]
            except (asyncio.TimeoutError, ValueError, p.ModbusError):
                v = None
            now = time.monotonic()
            if v is not None:
                last_answer = now
                if v != last:
                    if v >= ST_ERROR:
                        txt = describe(v)
                    elif v == ST_OK:
                        txt = "done"
                    elif v == ST_CHECKING and checking_since is None:
                        txt = "checking the file"
                    elif dsp and checking_since is not None:
                        txt = f"programming the DSP {v}%"
                    else:
                        txt = "idle" if v == ST_IDLE else f"{v}%"
                    print(f"  inverter status (reg {REG_PROGRESS}) = {v}  {txt}  [{now - t0:.0f} s]", flush=True)
                    last = v
                if v == ST_OK:
                    return "ok"
                if v >= ST_ERROR:
                    raise FlashError(f"inverter reported {describe(v)} (file rejected; the old firmware keeps running)")
                if v == ST_CHECKING and checking_since is None:
                    checking_since = now
                elif not dsp and v != ST_CHECKING and checking_since is not None:
                    return "unknown"       # was checking, now idle again: 100 was missed
            elif checking_since is not None and now - max(last_answer, checking_since) >= quiet:
                return "unknown"           # was checking, then silence: restarting
            await asyncio.sleep(pause)
        return "unknown"
    finally:
        if old is not None:
            lg.timeout = old
