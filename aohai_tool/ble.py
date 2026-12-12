"""Bluetooth transport (bleak: Linux/BlueZ, macOS/CoreBluetooth, Windows/WinRT)."""
from __future__ import annotations

import asyncio
import struct
import warnings

from bleak import BleakClient, BleakScanner

from . import protocol as p

SERVICE = "000000ff-0000-1000-8000-00805f9b34fb"
CHAR = "0000ff01-0000-1000-8000-00805f9b34fb"
MANUFACTURER_IDS = (0x3A61, 0x3A41)
NOT_FOUND = ("logger not found (is Bluetooth enabled on the logger? "
             "HaiPower app: Setting > General Setting > Bluetooth Enabled > Enable > Set)")


def _is_logger(dev, adv) -> bool:
    """A logger advertises the vendor's manufacturer id or the 0x00FF service; the name alone is not enough."""
    return (any(m in (adv.manufacturer_data or {}) for m in MANUFACTURER_IDS)
            or SERVICE in [u.lower() for u in (adv.service_uuids or [])])


def _name(dev, adv) -> str:
    return adv.local_name or dev.name or ""


def _rssi(adv) -> int:
    return adv.rssi if adv.rssi is not None else -999


def pick(found, target: str | None):
    """Choose the logger among scan results [(device, advertisement)]: returns (device, name).

    No target: the only logger in range (several -> error listing them). With a target (name or address):
    that device, the strongest one if it was seen more than once.
    """
    if target is None:
        cands = [(d, adv) for d, adv in found if _is_logger(d, adv)]
    else:
        cands = [(d, adv) for d, adv in found
                 if target == _name(d, adv) or target.lower() == d.address.lower()]
    cands.sort(key=lambda c: -_rssi(c[1]))
    if not cands:
        raise RuntimeError(NOT_FOUND)
    if target is None and len(cands) > 1:
        rows = "\n".join(f"  {_name(d, adv) or '?':14} {d.address}  RSSI {_rssi(adv)}" for d, adv in cands)
        raise RuntimeError(f"more than one logger in range, choose one with -d NAME:\n{rows}")
    dev, adv = cands[0]
    name = _name(dev, adv)
    if not name:
        raise RuntimeError(f"the logger at {dev.address} did not advertise its name (the protocol needs it); "
                           "try again or move closer")
    return dev, name


async def scan(timeout: float = 8.0) -> list[tuple[str, str, int]]:
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    out = []
    for dev, adv in found.values():
        if _is_logger(dev, adv):
            out.append((_name(dev, adv) or "?", dev.address, _rssi(adv)))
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
        found = await BleakScanner.discover(timeout=self.timeout, return_adv=True)
        dev, name = pick(list(found.values()), self.target)
        self.name = name.encode()
        self.client = BleakClient(dev)
        try:
            await self.client.connect()
            await self.client.start_notify(CHAR, self._on_notify)
            acquire = getattr(getattr(self.client, "_backend", None), "_acquire_mtu", None)
            if acquire:  # BlueZ reports the real MTU only after this
                try:
                    await acquire()
                except Exception:
                    pass
        except BaseException:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            raise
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
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return getattr(self.client, "mtu_size", 23) or 23

    async def request(self, func: int, body: bytes) -> tuple[int, bytes]:
        """Send one frame, wait for the reply with the same correlation id. Returns (func, body).

        Frames that do not parse or carry another correlation id are skipped; asyncio.TimeoutError if
        no matching reply arrives within `timeout` seconds."""
        self._corr = self._corr % 254 + 1
        frame = p.build_frame(self.name, func, body, self._corr)
        while not self._frames.empty():
            self._frames.get_nowait()
        self._buf.clear()
        chunk = max(20, self.mtu - 3)
        for i in range(0, len(frame), chunk):
            await self.client.write_gatt_char(CHAR, frame[i:i + chunk], response=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout   # for the whole exchange, not per frame
        while True:
            left = deadline - loop.time()
            if left <= 0:
                raise asyncio.TimeoutError()
            reply = await asyncio.wait_for(self._frames.get(), left)
            try:
                corr, rfunc, rbody = p.parse_frame(self.name, reply)
            except ValueError:
                continue                        # damaged frame or a frame for another logger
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
