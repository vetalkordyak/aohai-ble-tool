"""Bluetooth transport (bleak: Linux/BlueZ, macOS/CoreBluetooth, Windows/WinRT)."""
from __future__ import annotations

import asyncio
import struct

from bleak import BleakClient, BleakScanner

from . import protocol as p

SERVICE = "000000ff-0000-1000-8000-00805f9b34fb"
CHAR = "0000ff01-0000-1000-8000-00805f9b34fb"
MANUFACTURER_ID = 14945


def _is_logger(dev, adv) -> bool:
    name = adv.local_name or dev.name or ""
    return (MANUFACTURER_ID in (adv.manufacturer_data or {})
            or SERVICE in [u.lower() for u in (adv.service_uuids or [])]
            or (name.startswith("WF") and len(name) >= 8))


async def scan(timeout: float = 8.0) -> list[tuple[str, str, int]]:
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    out = []
    for dev, adv in found.values():
        if _is_logger(dev, adv):
            out.append((adv.local_name or dev.name or "?", dev.address, adv.rssi))
    return sorted(out, key=lambda x: -x[2])


class Logger:
    """One connected logger. Use as `async with Logger(name_or_address) as lg:`."""

    def __init__(self, target: str | None = None, timeout: float = 10.0) -> None:
        self.target, self.timeout = target, timeout
        self.name: bytes = b""
        self.client: BleakClient | None = None
        self._corr = 0
        self._buf = bytearray()
        self._frames: asyncio.Queue[bytes] = asyncio.Queue()

    async def __aenter__(self) -> "Logger":
        dev = None
        found = await BleakScanner.discover(timeout=self.timeout, return_adv=True)
        for d, adv in found.values():
            name = adv.local_name or d.name or ""
            if not _is_logger(d, adv):
                continue
            if self.target in (None, name, d.address) or (self.target or "").lower() == d.address.lower():
                dev, self.name = d, name.encode()
                break
        if dev is None:
            raise RuntimeError("logger not found (is Bluetooth enabled on the logger? "
                               "HaiPower app: Setting > General Setting > Bluetooth Enabled > Enable > Set)")
        self.client = BleakClient(dev)
        await self.client.connect()
        await self.client.start_notify(CHAR, self._on_notify)
        return self

    async def __aexit__(self, *exc) -> None:
        if self.client:
            await self.client.disconnect()

    def _on_notify(self, _char, data: bytearray) -> None:
        self._buf += data
        while len(self._buf) >= 2:
            need = struct.unpack(">H", self._buf[:2])[0] + 2
            if need < 10 or need > 0x700:
                self._buf.clear()
                return
            if len(self._buf) < need:
                return
            self._frames.put_nowait(bytes(self._buf[:need]))
            del self._buf[:need]

    @property
    def mtu(self) -> int:
        return getattr(self.client, "mtu_size", 23) or 23

    async def request(self, func: int, body: bytes) -> tuple[int, bytes]:
        """Send one frame, wait for the reply with the same correlation id. Returns (func, body)."""
        self._corr = self._corr % 254 + 1
        frame = p.build_frame(self.name, func, body, self._corr)
        while not self._frames.empty():
            self._frames.get_nowait()
        self._buf.clear()
        chunk = max(20, self.mtu - 3)
        for i in range(0, len(frame), chunk):
            await self.client.write_gatt_char(CHAR, frame[i:i + chunk], response=True)
        while True:
            reply = await asyncio.wait_for(self._frames.get(), self.timeout)
            corr, rfunc, rbody = p.parse_frame(self.name, reply)
            if corr == self._corr:
                return rfunc, rbody

    # ---- Modbus ------------------------------------------------------------------------------

    async def modbus(self, pdu: bytes, slave: int = 1) -> bytes:
        _, body = await self.request(p.FUNC_MODBUS, p.modbus_body(p.rtu(slave, pdu)))
        return p.parse_modbus_reply(body)

    def _max_regs(self) -> int:
        n = 125
        while n > 1 and 10 + max(((len(self.name) + 2 + 5 + 2 * n) + 15) // 16 * 16, 32) > self.mtu - 3:
            n -= 1
        return n

    async def read(self, start: int, count: int, holding: bool = False) -> list[int]:
        out: list[int] = []
        step = self._max_regs()
        while count > 0:
            n = min(step, count)
            pdu = await self.modbus(p.read_pdu(holding, start, n))
            if pdu[1] != 2 * n:
                raise ValueError("register count")
            out += struct.unpack(f">{n}H", pdu[2:2 + 2 * n])
            start, count = start + n, count - n
        return out

    async def write(self, addr: int, value: int) -> None:
        pdu = await self.modbus(p.write_single_pdu(addr, value))
        if pdu != p.write_single_pdu(addr, value):
            raise ValueError(f"unexpected write echo {pdu.hex()}")

    async def write_many(self, addr: int, values: list[int]) -> None:
        pdu = await self.modbus(p.write_multi_pdu(addr, values))
        if pdu[0] != 0x10:
            raise ValueError(f"unexpected reply {pdu.hex()}")

    # ---- logger parameters -------------------------------------------------------------------

    async def get_params(self, tags: list[int]) -> dict[int, bytes]:
        _, body = await self.request(p.FUNC_GET_PARAMS, p.get_params_body(tags))
        return p.parse_params_reply(body)

    async def set_params(self, items: list[tuple[int, bytes]]) -> None:
        await self.request(p.FUNC_SET_PARAMS, p.set_params_body(items))
