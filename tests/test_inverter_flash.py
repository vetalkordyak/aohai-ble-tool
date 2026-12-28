"""Offline test of the ARM transfer against a simulated ARM following docs/PROTOCOL.md."""
import asyncio, random, struct, zlib
from aohai_tool import inverter_flash as inf, protocol as p

_sleep = asyncio.sleep


async def _nosleep(*_):
    await _sleep(0)


inf.asyncio.sleep = _nosleep  # no real waiting in the tests


class FakeARM:
    """busy: erase answers exception 1 this many times; silent: erase gives no answer this many times;
    drop: chance of a lost reply (never for `end`); lose_end: the reply to `end` is lost;
    after_check: what holding 67 shows after 0 - "result" (100 / 201), "gone" (no answers), "idle" (90);
    busy_blocks: block numbers answered with exception 1 once before they are accepted."""

    def __init__(self, busy=5, drop=0.02, silent=0, lose_end=False, after_check="result", busy_blocks=()):
        self.busy, self.drop, self.silent, self.lose_end = busy, drop, silent, lose_end
        self.after_check, self.busy_blocks = after_check, set(busy_blocks)
        self.flash = bytearray()
        self.target = self.n = self.crc = None
        self.reg67 = 90
        self.polls = 0
        self.sent = {c: 0 for c in range(2, 7)}
        self.block_log = []
        self.timeout = 10.0

    async def modbus(self, pdu):
        fc = pdu[0]
        if fc == 0x06:
            self.target = struct.unpack(">H", pdu[3:5])[0]
            return pdu
        if fc == 0x03:
            if self.reg67 == 0:
                self.polls += 1
                if self.polls > 3:
                    if self.after_check == "gone":
                        raise asyncio.TimeoutError()
                    if self.after_check == "idle":
                        self.reg67 = 90
                    else:
                        self.reg67 = 100 if zlib.crc32(bytes(self.flash[:self.n])) == self.crc else 201
            return bytes([3, 2]) + struct.pack(">H", self.reg67)
        cmd, ln = pdu[1], struct.unpack(">H", pdu[2:4])[0]
        data = pdu[4:4 + ln]
        assert ln == len(data)
        self.sent[cmd] += 1
        if cmd != 6 and random.random() < self.drop:
            raise asyncio.TimeoutError()
        if cmd == 2: self.n = struct.unpack(">I", data)[0]
        elif cmd == 3: self.crc = struct.unpack(">I", data)[0]
        elif cmd == 4:
            if self.silent:
                self.silent -= 1
                raise asyncio.TimeoutError()
            if self.busy:
                self.busy -= 1
                raise p.ModbusError("Modbus exception 1 for function 0x17", 1)
            self.flash = bytearray(b"\xff" * self.n)
        elif cmd == 5:
            i = struct.unpack(">H", data[:2])[0]
            self.block_log.append(i)
            if i in self.busy_blocks:
                self.busy_blocks.discard(i)
                raise p.ModbusError("Modbus exception 1 for function 0x17", 1)
            self.flash[i * 1024:i * 1024 + len(data) - 2] = data[2:]
            return bytes([0x17, 5, 0, 2]) + data[:2]
        elif cmd == 6:
            self.reg67 = 0
            if self.lose_end:
                raise asyncio.TimeoutError()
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
    upg, payload = make(5000)
    arm = FakeARM()
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    assert arm.target == 1 and arm.n == 5000 and bytes(arm.flash) == payload
    assert arm.sent[6] == 1
    assert asyncio.run(inf.wait_result(arm)) == "ok"
    assert arm.timeout == 10.0  # the short poll timeout is restored


def test_double_header_sent_verbatim():
    inner, _ = make(3000)
    upg = struct.pack(">IIIQ", 0, len(inner), zlib.crc32(inner), 0) + inner
    arm = FakeARM(busy=0, drop=0)
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    assert bytes(arm.flash) == inner  # same bytes the logger would send


def test_lost_end_reply_sent_once():
    upg, _ = make(3000)
    arm = FakeARM(busy=0, drop=0, lose_end=True)
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))  # must not raise
    assert arm.sent[6] == 1
    assert asyncio.run(inf.wait_result(arm)) == "ok"
    assert arm.sent[6] == 1


def test_missed_100_is_unknown_not_failure():
    upg, _ = make(2048)
    for after in ("gone", "idle"):
        arm = FakeARM(busy=0, drop=0, after_check=after)
        asyncio.run(inf.direct_transfer(arm, upg, "arm"))
        assert asyncio.run(inf.wait_result(arm, timeout=5, quiet=0.2)) == "unknown", after


def test_no_status_at_all_is_unknown():
    class Dead(FakeARM):
        async def read(self, *a, **k):
            raise asyncio.TimeoutError()
    assert asyncio.run(inf.wait_result(Dead(), timeout=0.2)) == "unknown"


def test_silent_erase_then_success():
    upg, payload = make(3000)
    arm = FakeARM(busy=3, drop=0, silent=20)
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    assert bytes(arm.flash) == payload and arm.sent[4] == 24


def test_erase_deadline():
    upg, _ = make(3000)
    arm = FakeARM(busy=0, drop=0, silent=10 ** 9)
    try:
        asyncio.run(inf.direct_transfer(arm, upg, "arm", erase_wait=0.2))
    except inf.FlashError as e:
        assert "busy" in str(e)
    else:
        raise AssertionError("expected FlashError")
    assert arm.sent[5] == 0 and arm.sent[6] == 0


def test_block_exception_1_is_resent():
    upg, payload = make(4096)
    arm = FakeARM(busy=0, drop=0, busy_blocks=[2])
    asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    assert arm.block_log == [0, 1, 2, 2, 3] and bytes(arm.flash) == payload


def test_block_exception_1_is_bounded():
    class Stuck(FakeARM):
        async def modbus(self, pdu):
            if pdu[:2] == b"\x17\x05":
                self.sent[5] += 1
                raise p.ModbusError("Modbus exception 1 for function 0x17", 1)
            return await super().modbus(pdu)
    upg, _ = make(2048)
    arm = Stuck(busy=0, drop=0)
    try:
        asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    except inf.FlashError:
        pass
    else:
        raise AssertionError("expected FlashError")
    assert arm.sent[5] == 5 and arm.sent[6] == 0


def test_size_refused_stops():
    class Refuses(FakeARM):
        async def modbus(self, pdu):
            if pdu[:2] == b"\x17\x02":
                raise p.ModbusError("Modbus exception 1 for function 0x17", 1)
            return await super().modbus(pdu)
    upg, _ = make(2048)
    arm = Refuses(busy=0, drop=0)
    try:
        asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    except inf.FlashError as e:
        assert "refused" in str(e)
    else:
        raise AssertionError("expected FlashError")
    assert arm.sent[4] == 0


def test_select_target_error_is_flash_error():
    class NoWrite(FakeARM):
        async def write(self, addr, value):
            raise ValueError("unexpected write echo")
    upg, _ = make(2048)
    arm = NoWrite(busy=0, drop=0)
    try:
        asyncio.run(inf.direct_transfer(arm, upg, "arm"))
    except inf.FlashError as e:
        assert "target" in str(e)
    else:
        raise AssertionError("expected FlashError")
    assert arm.sent[2] == 0


def test_error_status():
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
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
    print("ok")


class FakeDSP(FakeARM):
    """After the CRC check the ARM programs the DSP: holding 67 climbs 10, 20 ... 90, then `final`."""

    def __init__(self, final=100, **kw):
        super().__init__(busy=0, drop=0, **kw)
        self.final, self.steps = final, None

    async def modbus(self, pdu):
        if pdu[0] != 0x03:
            return await super().modbus(pdu)
        if self.reg67 == 0 and self.steps is None:
            self.polls += 1
            if self.polls > 3:
                self.steps = list(range(10, 100, 10)) + [self.final]
        elif self.steps is not None:
            if not self.steps:
                raise asyncio.TimeoutError()        # final None: the ARM went silent after 90
            nxt = self.steps.pop(0)
            if nxt is None:
                raise asyncio.TimeoutError()
            self.reg67 = nxt
        return bytes([3, 2]) + struct.pack(">H", self.reg67)


def test_dsp_progress_to_ok():
    dsp = FakeDSP()
    upg, payload = make(5000)
    asyncio.run(inf.direct_transfer(dsp, upg, "dsp"))
    assert dsp.target == 0x0010
    assert asyncio.run(inf.wait_result(dsp, kind="dsp")) == "ok"   # 90 on the way is progress, not idle


def test_dsp_error_is_described():
    dsp = FakeDSP(final=205)
    upg, _ = make(3000)
    asyncio.run(inf.direct_transfer(dsp, upg, "dsp"))
    try:
        asyncio.run(inf.wait_result(dsp, kind="dsp"))
    except inf.FlashError as e:
        assert "handshake" in str(e)
    else:
        raise AssertionError("no error")


def test_dsp_silence_is_unknown():
    dsp = FakeDSP(final=None)
    upg, _ = make(3000)
    asyncio.run(inf.direct_transfer(dsp, upg, "dsp"))
    assert asyncio.run(inf.wait_result(dsp, kind="dsp", timeout=5, quiet=0.2)) == "unknown"


def test_error_table():
    assert inf.describe(201) == "error 201: file CRC error"
    assert inf.describe(211).endswith("update timeout")
    assert "unknown" in inf.describe(250)
