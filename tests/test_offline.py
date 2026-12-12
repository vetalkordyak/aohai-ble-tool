"""Offline tests: download server ranges, write checks, frame parsing, logger choice. No Bluetooth, no network."""
import asyncio, http.client, struct
from types import SimpleNamespace as NS
from aohai_tool import ble, cli, ota, protocol as p, registers as reg

DATA = bytes(range(256)) * 4  # 1024 bytes


def _get(srv, rng=None, path=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    c.request("GET", path or "/" + srv.url().rsplit("/", 1)[1], headers={"Range": rng} if rng else {})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, r.getheader("Content-Range"), body


def test_range_server():
    with ota.RangeServer(DATA, "my fw#1.bin", "127.0.0.1") as srv:
        assert srv.url() == f"http://127.0.0.1:{srv.port}/my%20fw%231.bin"
        assert _get(srv) == (200, None, DATA)
        assert _get(srv, "bytes=0-19") == (206, "bytes 0-19/1024", DATA[:20])
        assert _get(srv, "bytes=20-") == (206, "bytes 20-1023/1024", DATA[20:])
        assert srv.sent == 1024 and srv.progress == 100
        assert _get(srv, "bytes=1000-5000") == (206, "bytes 1000-1023/1024", DATA[1000:])
        assert _get(srv, "bytes=-24") == (206, "bytes 1000-1023/1024", DATA[-24:])
        assert _get(srv, "bytes=-5000") == (206, "bytes 0-1023/1024", DATA)
        assert _get(srv, "bytes=1024-") == (416, "bytes */1024", b"")
        assert _get(srv, "bytes=5000-6000") == (416, "bytes */1024", b"")
        assert _get(srv, "bytes=30-20") == (416, "bytes */1024", b"")
        assert _get(srv, "bytes=-0") == (416, "bytes */1024", b"")
        assert _get(srv, "lines=1-2")[0] == 200            # unknown unit: header ignored
        assert _get(srv, path="/other.bin")[0] == 404
        assert _get(srv, path="/../etc/passwd")[0] == 404
        assert srv.httpd.server_address[0] == "127.0.0.1"  # not 0.0.0.0


def test_no_local_serving_without_logger_ip():
    for ip in (None, "", "0.0.0.0"):
        try:
            ota.local_ip_towards(ip)
        except OSError:
            pass
        else:
            raise AssertionError(ip)
    assert ota.local_ip_towards("127.0.0.1") == "127.0.0.1"


def _refused(addr, raw, force=False, **kw):
    try:
        reg.check_write(addr, raw, force, **kw)
    except ValueError as e:
        return str(e)
    return None


def test_check_write():
    assert "limits unknown" in _refused(189, 500)                       # R1: writable, no min/max
    assert any("limits unknown" in n for n in reg.check_write(189, 500, True))
    assert _refused(141, 20) is None and "outside" in _refused(141, 95)  # limits 5..90
    assert "16-bit" in _refused(189, 65536, True) and "16-bit" in _refused(189, -32769, True)   # R2
    assert "16-bit" in _refused(40000, 70000, True)
    assert _refused(75, -50) is None and _refused(75, 65486) is None     # signed limits -100..100
    assert "outside" in _refused(75, 150) and "outside" in _refused(75, 65000)
    assert "blocked" in _refused(66, 1, True) and "blocked" in _refused(65, 1, True)
    assert any("0x42" in n for n in reg.check_write(322, 1, True))       # R4
    assert not any("0x42" in n for n in reg.check_write(322, 1, True, single=False))


def test_find_ambiguous_cloud_key():
    assert reg.find("offLineLoadFirstStopSoc")["addr"] == 141
    assert reg.find("time_year")["addr"] == 21 and reg.find("21")["addr"] == 21
    try:
        reg.find("sysTime")
    except KeyError as e:
        assert "time_year (21)" in e.args[0] and "time_second (26)" in e.args[0]
    else:
        raise AssertionError("expected KeyError")


def test_readback_modulo():
    """R3: -50 written to a signed register reads back as 65486 and that counts as equal."""
    class FakeLogger:
        store = {75: 0}
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *e): pass
        async def read(self, addr, n, holding=False): return [self.store[addr]]
        async def write(self, addr, v): self.store[addr] = v & 0xFFFF
    real, ble.Logger = ble.Logger, FakeLogger
    try:
        a = NS(yes=True, device=None)
        asyncio.run(cli._do_write(a, 75, [-50]))          # would sys.exit on a read-back mismatch
        assert FakeLogger.store[75] == 65486
        asyncio.run(cli._do_write(a, 75, [-50]))          # "already set"
    finally:
        ble.Logger = real


def test_parse_frame():
    name = b"WF00000000"
    f = p.build_frame(name, 0x19, b"\x00\x01\x00\x15", 7)
    assert p.parse_frame(name, f) == (7, 0x19, p.decrypt(f[8:-2])[len(name):])
    bad = bytearray(f[:-2 - 5])                            # ciphertext not a multiple of 16, CRC fixed up
    bad[:2] = struct.pack(">H", len(bad))
    bad += struct.pack(">H", p.crc16(bytes(bad)))
    for frame, why in ((f[:-1], "truncated"), (bytes(bad), "ciphertext"), (f[:9], "short")):
        try:
            p.parse_frame(name, frame)
        except ValueError as e:
            assert why in str(e), (why, e)
        else:
            raise AssertionError(why)


def test_request_skips_foreign_frames():
    """ble.request: junk and replies with another correlation id are skipped; one overall deadline."""
    name = b"WF00000000"

    class Client:
        mtu_size = 247
        async def write_gatt_char(self, char, data, response=True):
            lg._frames.put_nowait(b"\x00\x10" + b"\x55" * 16)                      # junk
            lg._frames.put_nowait(p.build_frame(b"WF99999999", 0x19, b"x", lg._corr))  # another logger
            lg._frames.put_nowait(p.build_frame(name, 0x19, b"old", lg._corr + 1))     # another request
            if answer:
                lg._frames.put_nowait(p.build_frame(name, 0x19, b"new", lg._corr))

    async def run():
        return await lg.request(0x19, b"")
    lg = ble.Logger(timeout=0.3)
    lg.name, lg.client = name, Client()
    answer = True
    assert asyncio.run(run())[1].rstrip(b"\0") == b"new"
    answer = False
    try:
        asyncio.run(run())
    except asyncio.TimeoutError:
        pass
    else:
        raise AssertionError("expected a timeout")


def _adv(name, rssi, mfr=None, svc=()):
    return NS(local_name=name, rssi=rssi, manufacturer_data={mfr: b""} if mfr else {}, service_uuids=list(svc))


def _pick(found, target=None):
    try:
        return ble.pick(found, target)[1]
    except RuntimeError as e:
        return f"error: {e}"


def test_pick_logger():
    a = (NS(address="AA:01", name=None), _adv("WF00000001", -70, 0x3A61))
    b = (NS(address="AA:02", name=None), _adv("WF00000002", -50, 0x3A41))
    c = (NS(address="AA:03", name=None), _adv("WF00000003", -40))                 # name only: not a logger
    d = (NS(address="AA:04", name=None), _adv(None, -30, svc=[ble.SERVICE]))      # logger without a name
    assert _pick([a, c]) == "WF00000001"
    assert "WF00000001" in _pick([a, b]) and "WF00000002" in _pick([a, b]) and "more than one" in _pick([a, b])
    assert _pick([a, b], "WF00000001") == "WF00000001" and _pick([a, b], "aa:02") == "WF00000002"
    assert "not found" in _pick([c]) and "not found" in _pick([a], "WF00000009")
    assert "did not advertise its name" in _pick([d]) and "did not advertise its name" in _pick([a, d], "AA:04")
    far = (NS(address="AA:05", name=None), _adv("WF00000001", -90, 0x3A61))
    assert ble.pick([far, a], "WF00000001")[0].address == "AA:01"                 # strongest wins


def test_version_field():
    cat = cli.catalog()
    inst = {"version_a": "ADBA03", "version_b": "DAAA17", "version_c": "XXXX00"}
    assert cli.version_field("arm", "ADBA04", inst, cat) == ("version_a", "upgrade")
    assert cli.version_field("arm", "ADBA03", inst, cat) == ("version_a", "same")
    assert cli.version_field("arm", "ADBA02", inst, cat) == ("version_a", "downgrade")
    assert cli.version_field("dsp", "DAAA17", inst, cat) == ("version_b", "same")
    assert cli.version_field("arm", "ADCA01", inst, cat) == ("version_a", "mismatch")
    assert cli.version_field("arm", None, inst, cat) == ("version_a", "unknown")
    other = {"version_a": "QQQQ01", "version_b": "DAAA17", "version_c": ""}
    assert cli.version_field("arm", "ADBA04", other, cat) == (None, "mismatch")
    assert cli.version_field("dsp", "DBBB01", other, cat) == ("version_b", "mismatch")
    assert cli.version_field("arm", "ADBA04", {"version_a": "", "version_b": "00", "version_c": "00"}, cat) \
        == (None, "unknown")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
    print("ok")
