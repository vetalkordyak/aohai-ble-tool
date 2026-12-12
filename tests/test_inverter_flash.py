"""Offline test of the ARM transfer against a simulated ARM (replies as observed on the ARM firmware)."""
import asyncio, random, struct, zlib
from aohai_tool import inverter_flash as inf, protocol as p


class FakeARM:
    def __init__(self, busy=5, drop=0.02):
        self.busy, self.drop, self.flash = busy, drop, bytearray()
        self.target = self.n = self.crc = None
        self.reg67 = 90
        self.polls = 0

    async def modbus(self, pdu):
        if random.random() < self.drop:
            raise asyncio.TimeoutError()
        fc = pdu[0]
        if fc == 0x06:
            self.target = struct.unpack(">H", pdu[3:5])[0]
            return pdu
        if fc == 0x03:
            self.polls += 1
            if self.polls > 3 and self.reg67 == 0:
                self.reg67 = 100 if zlib.crc32(bytes(self.flash[:self.n])) == self.crc else 201
            return bytes([3, 2]) + struct.pack(">H", self.reg67)
        cmd, ln = pdu[1], struct.unpack(">H", pdu[2:4])[0]
        data = pdu[4:4 + ln]
        assert ln == len(data)
        if cmd == 2: self.n = struct.unpack(">I", data)[0]
        elif cmd == 3: self.crc = struct.unpack(">I", data)[0]
        elif cmd == 4:
            if self.busy:
                self.busy -= 1
                raise p.ModbusError("Modbus exception 1 for function 0x17")
            self.flash = bytearray(b"\xff" * self.n)
        elif cmd == 5:
            i = struct.unpack(">H", data[:2])[0]
            self.flash[i * 1024:i * 1024 + len(data) - 2] = data[2:]
            return bytes([0x17, 5, 0, 2]) + data[:2]
        elif cmd == 6: self.reg67 = 0
        return bytes([0x17, cmd, 0, 2, 0, 0])

    async def write(self, addr, value):
        r = await self.modbus(p.write_single_pdu(addr, value))
        assert r == p.write_single_pdu(addr, value)

    async def read(self, start, count, holding=False):
        r = await self.modbus(p.read_pdu(holding, start, count))
        return list(struct.unpack(f">{count}H", r[2:]))


def make(n):
    payload = bytes(random.getrandbits(8) for _ in range(n))
    return struct.pack(">IIIQ", 0, n, zlib.crc32(payload), 0) + payload, payload


def test_transfer():
    _real = asyncio.sleep; inf.asyncio.sleep = lambda *_: _real(0)
    upg, payload = make(5000)
    arm = FakeARM()
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    assert arm.target == 1 and arm.n == 5000 and bytes(arm.flash) == payload
    assert asyncio.run(inf.wait_result(arm)) == 100


def test_double_header_sent_verbatim():
    inner, _ = make(3000)
    upg = struct.pack(">IIIQ", 0, len(inner), zlib.crc32(inner), 0) + inner
    arm = FakeARM(busy=0, drop=0)
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    assert bytes(arm.flash) == inner  # same bytes the logger would send



def test_error_status():
    _real = asyncio.sleep; inf.asyncio.sleep = lambda *_: _real(0)
    upg, _ = make(2048)
    arm = FakeARM(busy=0, drop=0)
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    arm.flash[0] ^= 0xFF  # external flash content corrupted -> ARM reports 201
    try:
        asyncio.run(inf.wait_result(arm))
    except inf.FlashError as e:
        assert "201" in str(e)
    else:
        raise AssertionError("expected FlashError")


def test_block_frame_fits():
    pdu = inf.cmd_pdu(5, b"\0\x01" + b"\xaa" * 1024)
    frame = p.build_frame(b"WF00000000", p.FUNC_MODBUS, p.modbus_body(p.rtu(1, pdu)), 1)
    assert len(frame) <= 0x600, len(frame)


if __name__ == "__main__":
    test_transfer(); test_double_header_sent_verbatim(); test_error_status(); test_block_frame_fits(); print("ok")
