"""aohai - command line tool for Aohai-platform inverters over the stock BLE logger."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from importlib import resources
from pathlib import Path

import requests

from . import firmware as fw

CACHE = Path(os.environ.get("AOHAI_FIRMWARE_DIR", Path.cwd() / "firmware"))


def _ascii(regs: list[int], start: int, count: int) -> str:
    b = b"".join(regs[a].to_bytes(2, "big") for a in range(start, start + count))
    return b.replace(b"\0", b"").decode("ascii", "ignore").strip()


def versions_from_holding(h: list[int]) -> dict:
    return {
        "serial": _ascii(h, 5, 8),
        "version_a": _ascii(h, 28, 3),
        "version_b": _ascii(h, 31, 2) + f"{h[33]:02d}",
        "version_c": _ascii(h, 34, 2) + f"{h[36]:02d}",
    }


def catalog() -> list[dict]:
    return json.loads(resources.files("aohai_tool").joinpath("catalog.json").read_text())["firmware"]


# ---- commands -----------------------------------------------------------------------------------

async def cmd_scan(a) -> None:
    from .ble import scan
    rows = await scan(a.timeout)
    if not rows:
        print("no loggers found")
    for name, addr, rssi in rows:
        print(f"{name:14} {addr:40} RSSI {rssi}")


async def cmd_info(a) -> None:
    from .ble import Logger
    async with Logger(a.device) as lg:
        h = await lg.read(0, 70, holding=True)
        print(json.dumps({"logger": lg.name.decode(), **versions_from_holding(h)}, indent=2))


async def cmd_read(a) -> None:
    from .ble import Logger
    async with Logger(a.device) as lg:
        vals = await lg.read(a.start, a.count, holding=a.table == "holding")
    for i, v in enumerate(vals):
        print(f"{a.start + i:5}  {v:6}  0x{v:04x}  {v - 65536 if v & 0x8000 else v:6}")


async def cmd_write(a) -> None:
    from .ble import Logger
    from .registers import check_write
    vals = a.values
    print(f"write holding {a.addr}{'..' + str(a.addr + len(vals) - 1) if len(vals) > 1 else ''} = {vals}")
    try:
        notes = [n for i, v in enumerate(vals) for n in check_write(a.addr + i, v, a.force)]
    except ValueError as e:
        sys.exit(f"refused: {e}")
    if any((r & 0xFF) == 0x42 for r in range(a.addr, a.addr + len(vals))) and len(vals) == 1:
        notes.append("the logger treats a single write to a register whose low byte is 0x42 "
                     "(66, 322, ...) as a special command: it pauses cloud polling and reboots after 1 hour")
    for n in notes:
        print(f"WARNING: {n}")
    await _do_write(a, a.addr, vals)


async def _do_write(a, addr: int, vals: list[int]) -> None:
    from .ble import Logger
    if not a.yes:
        print("dry run: nothing sent. Add --yes to write.")
        return
    async with Logger(a.device) as lg:
        before = await lg.read(addr, len(vals), holding=True)
        print(f"current: {before}")
        if before == vals:
            print("already set, nothing written")
            return
        if len(vals) == 1:
            await lg.write(addr, vals[0])
        else:
            await lg.write_many(addr, vals)
        after = await lg.read(addr, len(vals), holding=True)
        print(f"read back: {after}")
        if after != vals:
            sys.exit("read-back differs: the inverter did not accept the value")


async def _backup(lg, path: Path) -> None:
    import datetime
    from .protocol import ModbusError
    from .registers import BACKUP_RANGES
    regs: dict[str, int] = {}
    for start, n in BACKUP_RANGES:
        try:
            for i, v in enumerate(await lg.read(start, n, holding=True)):
                regs[str(start + i)] = v
        except (ModbusError, ValueError, asyncio.TimeoutError):
            pass
    path.write_text(json.dumps({"logger": lg.name.decode(), "time": datetime.datetime.now().isoformat(timespec="seconds"),
                                "holding": regs}, indent=1))
    print(f"backup of {len(regs)} holding registers -> {path}")


async def cmd_backup(a) -> None:
    import datetime
    from .ble import Logger
    path = Path(a.file or f"backup-{datetime.datetime.now():%Y%m%d-%H%M%S}.json")
    async with Logger(a.device) as lg:
        await _backup(lg, path)


async def cmd_action(a) -> None:
    import datetime
    from .ble import Logger
    from .registers import ACTIONS
    addr, value, what = ACTIONS[a.name]
    print(f"{a.name}: {what}  (holding {addr} = {value})")
    if not a.yes:
        print("dry run: nothing sent. Add --yes to run it.")
        return
    if a.name == "factory-reset":
        if input('type FACTORY RESET to continue: ').strip() != "FACTORY RESET":
            sys.exit("cancelled")
    async with Logger(a.device) as lg:
        if a.name == "factory-reset":
            await _backup(lg, Path(f"backup-before-factory-reset-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"))
        await lg.write(addr, value)
    print("sent")


def cmd_regs(a) -> None:
    from .registers import HOLDING
    for r in HOLDING.values():
        if not a.all and (r["safety"] not in ("safe", "caution") or r["rw"] == "RO"):
            continue
        lim = f"{r['min']}..{r['max']}" if r["min"] is not None else ""
        print(f"{r['addr']:5} {r['name']:34} {r.get('cloud_key') or '':26} x{r['scale']:<6g} "
              f"{r.get('unit') or '':8} {lim:14} {r['safety']}")


async def cmd_get(a) -> None:
    from .ble import Logger
    from .registers import HOLDING, find, fmt
    regs = [find(k) for k in a.keys] or [r for r in HOLDING.values() if r["safety"] in ("safe", "caution")]
    async with Logger(a.device) as lg:
        lo, hi = min(r["addr"] for r in regs), max(r["addr"] for r in regs)
        cache: dict[int, int] = {}
        for start in range(lo, hi + 1, 100):
            n = min(100, hi + 1 - start)
            if any(start <= r["addr"] < start + n for r in regs):
                cache.update(zip(range(start, start + n), await lg.read(start, n, holding=True)))
    for r in regs:
        raw = cache[r["addr"]]
        print(f"{r['addr']:5} {r['name']:34} {fmt(r, raw):>14}   raw {raw}")


async def cmd_set(a) -> None:
    from .registers import check_write, find, fmt, to_raw
    r = find(a.key)
    raw = int(a.value) if a.raw else to_raw(r, float(a.value))
    print(f"set {r['name']} (holding {r['addr']}) = {fmt(r, raw)}  [raw {raw}]")
    try:
        notes = check_write(r["addr"], raw, a.force)
    except ValueError as e:
        sys.exit(f"refused: {e}")
    for n in notes:
        print(f"WARNING: {n}")
    await _do_write(a, r["addr"], [raw])


def _tag(x: str) -> int:
    from .protocol import PARAM_BY_NAME
    return PARAM_BY_NAME[x] if x in PARAM_BY_NAME else int(x, 0)


async def cmd_logger(a) -> None:
    from .ble import Logger
    from .protocol import DANGEROUS_PARAMS, LOGGER_PARAMS
    if a.lcmd == "params":
        for t, n in sorted(LOGGER_PARAMS.items()):
            print(f"0x{t:02x}  {n}{'  (needs --yes)' if t in DANGEROUS_PARAMS else ''}")
        return
    if a.lcmd == "get":
        tags = [_tag(x) for x in (a.tags or ["version", "serial", "server", "server_port", "time", "wifi_ssid"])]
        async with Logger(a.device) as lg:
            vals = await lg.get_params(tags)
        for t in tags:
            v = vals.get(t, b"")
            print(f"0x{t:02x} {LOGGER_PARAMS.get(t, ''):22} {v.decode('utf-8', 'replace')}")
        return
    tag, value = _tag(a.tag), a.value.encode()
    print(f"set logger param 0x{tag:02x} ({LOGGER_PARAMS.get(tag, '?')}) = {a.value!r}")
    if not a.yes:
        print("dry run: nothing sent. Add --yes to send."
              + ("  WARNING: this parameter reboots, wipes or changes connectivity." if tag in DANGEROUS_PARAMS else ""))
        return
    async with Logger(a.device) as lg:
        await lg.set_params([(tag, value)])
        if tag not in (0x20, 0x23, 0x50):
            print("read back:", (await lg.get_params([tag])).get(tag, b"").decode("utf-8", "replace"))


def cmd_fw_list(a) -> None:
    rows = list(catalog())
    if a.cloud:
        from .cloud import Cloud
        user = a.user or os.environ.get("AOHAI_USER") or input("HaiPower login: ")
        pw = os.environ.get("AOHAI_PASSWORD") or getpass.getpass("HaiPower password: ")
        c = Cloud(user, pw, a.server)
        for d in c.devices():
            csn, dsn = d.get("csn"), d.get("dsn") or d.get("sn")
            up = c.upgrade_list(csn, dsn)
            print(f"device {dsn} logger {csn}: installed ARM {up.get('m3versionName')} "
                  f"DSP {up.get('fwName')} logger {up.get('firmwareVersion')}")
            for url in (up.get("inverterFirmwares") or []) + (up.get("collectorFirmwares") or []):
                if not any(r["url"] == url for r in rows):
                    rows.append({"kind": "?", "version": Path(url).stem, "url": url, "models": ["cloud"]})
    for r in rows:
        print(f"{r['kind']:7} {r['version']:12} {', '.join(r.get('models', [])):24} {r['url']}")


def cmd_fw_download(a) -> None:
    url = a.what
    if not url.startswith("http"):
        hits = [r for r in catalog() if a.what.lower() in (r["version"].lower(), Path(r["url"]).name.lower())]
        if not hits:
            sys.exit(f"{a.what}: not in catalog; pass a full URL")
        url = hits[0]["url"]
    CACHE.mkdir(parents=True, exist_ok=True)
    dst = CACHE / Path(url).name
    with requests.get(url, stream=True, timeout=30) as r:
        r.raise_for_status()
        tmp = dst.with_suffix(dst.suffix + ".part")
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
        tmp.replace(dst)
    info = fw.inspect(dst)
    print(f"{dst}  {info.kind} {info.version}  CRC {'OK' if info.crc_ok else 'BAD'}")
    if not info.ok:
        sys.exit("downloaded file failed validation")


def cmd_fw_info(a) -> None:
    for p in a.files:
        i = fw.inspect(p)
        print(f"{p}\n  kind {i.kind}  version {i.version}  size {i.size}  "
              f"length {'OK' if i.length_ok else 'BAD'}  CRC32 {'OK' if i.crc_ok else 'BAD'}")
        for n in i.notes:
            print(f"  {n}")


def resolve_file(what: str) -> Path:
    p = Path(what)
    if p.exists():
        return p
    hits = [r for r in catalog() if what.lower() in (r["version"].lower(), Path(r["url"]).name.lower())]
    if not hits:
        sys.exit(f"{what}: no such file and not in the catalog")
    p = CACHE / Path(hits[0]["url"]).name
    if not p.exists():
        a = argparse.Namespace(what=hits[0]["url"])
        cmd_fw_download(a)
    return p


def preflight(path: Path, unofficial: bool) -> tuple[fw.FirmwareInfo, dict | None]:
    info = fw.inspect(path)
    print(f"file    {path}")
    print(f"type    {info.kind}   version {info.version}   size {info.size}")
    print(f"header  length {'OK' if info.length_ok else 'BAD'}   CRC32 {'OK' if info.crc_ok else 'BAD'}")
    if not info.ok:
        sys.exit("refused: the file failed validation")
    off = fw.official(path, catalog())
    if off:
        print(f"official vendor file ({off['url']})")
    elif not unofficial:
        sys.exit("refused: not a known official file (SHA-256 not in the catalog). "
                 "Use --unofficial if you built it yourself and accept the risk.")
    else:
        print("WARNING: UNOFFICIAL FILE - you are flashing firmware the vendor did not release")
    return info, off


async def _logger_version(device: str | None) -> str | None:
    from .ble import Logger
    try:
        async with Logger(device, timeout=8) as lg:
            return (await lg.get_params([0x15])).get(0x15, b"").decode(errors="replace")
    except Exception:
        return None


async def flash_logger(a, path: Path, off: dict | None) -> None:
    import time
    from .ble import Logger
    from . import ota
    try:
        ota.check_logger_image(path)
    except ValueError as e:
        sys.exit(f"refused: {e}")
    async with Logger(a.device) as lg:
        p = await lg.get_params([0x15, 0x0E, 0x38])
        device = lg.name.decode()
    before = p.get(0x15, b"").decode(errors="replace")
    ip = p.get(0x0E, b"").decode(errors="replace") or None
    print(f"logger  {device}  firmware {before}  ip {ip}  wifi {p.get(0x38, b'').decode(errors='replace')}")
    use_vendor = off is not None and not a.local
    server = None
    if use_vendor:
        url = off["url"]
        print(f"the logger will download the file itself from {url}")
    else:
        server = ota.RangeServer(path, port=a.port)
        url = server.url(local_ip_towards_or_exit(ip))
        print(f"the logger will download the file from this computer: {url}")
        print("(the logger must reach this computer over Wi-Fi; allow incoming connections in the firewall)")
    value = ota.upgrade_value(ota.K_LOGGER, url)
    print(f"command: logger param 0x50 = {value.decode()}")
    if not a.yes:
        print("dry run: nothing sent. Add --yes to start the update.")
        return
    with (server or _Null()):
        async with Logger(device) as lg:
            await lg.set_params([(0x50, value)])
        print("update started; the logger stops answering over BLE while it downloads")
        t0, last = time.time(), -1
        while time.time() - t0 < 900:
            await asyncio.sleep(5)
            if server:
                if server.progress != last:
                    last = server.progress
                    print(f"  downloaded {last}%")
                if server.sent < server.size:
                    if time.time() - t0 > 120 and not server.requests:
                        sys.exit("the logger never contacted this computer: check Wi-Fi/firewall/IP")
                    continue
            if time.time() - t0 < 45:
                continue
            v = await _logger_version(device)
            if v:
                print(f"logger answers again: firmware {v} (was {before})")
                return
        sys.exit("no answer from the logger after 15 minutes; it keeps the old firmware if the update failed")


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False


def local_ip_towards_or_exit(ip: str | None) -> str:
    from .ota import local_ip_towards
    try:
        return local_ip_towards(ip)
    except OSError as e:
        sys.exit(f"cannot find a local address towards the logger ({ip}): {e}")


def cmd_flash(a) -> None:
    path = resolve_file(a.file)
    info, off = preflight(path, a.unofficial)
    if info.kind == "dsp" and not off:
        sys.exit("refused: only official DSP (power stage) firmware can be flashed")
    if info.kind == "logger":
        asyncio.run(flash_logger(a, path, off))
        return
    asyncio.run(flash_inverter(a, path, info, off))


async def _inverter_versions(device: str | None) -> dict | None:
    from .ble import Logger
    try:
        async with Logger(device, timeout=8) as lg:
            return versions_from_holding(await lg.read(0, 70, holding=True))
    except Exception:
        return None


async def flash_inverter(a, path: Path, info, off: dict | None) -> None:
    import time
    from .ble import Logger
    from . import inverter_flash as inf, ota
    kind = info.kind
    if kind not in ("arm", "dsp"):
        sys.exit(f"refused: cannot tell whether {path.name} is ARM or DSP firmware")
    if a.direct and kind == "dsp":
        sys.exit("refused: DSP firmware is only sent the vendor way (by the logger); drop --direct")
    upg = path.read_bytes()
    payload, n, _ = inf.split(upg)
    async with Logger(a.device) as lg:
        device = lg.name.decode()
        before = versions_from_holding(await lg.read(0, 70, holding=True))
        prm = await lg.get_params([0x0E])
    ip = prm.get(0x0E, b"").decode(errors="replace") or None
    print(f"inverter versions now: {before}")
    print(f"target  {kind.upper()}  {n} bytes = {(n + 1023) // 1024} blocks of 1 KB")
    server = None
    if a.direct:
        print("method  direct: this computer sends the file over Bluetooth (logger Modbus passthrough)")
        print("        keep the computer close to the logger; the transfer takes roughly 10-30 minutes")
    else:
        if off is not None and not a.local:
            url = off["url"]
            print(f"method  logger: the logger downloads {url} and sends it to the inverter")
        else:
            server = ota.RangeServer(path, port=a.port)
            url = server.url(local_ip_towards_or_exit(ip))
            print(f"method  logger: the logger downloads the file from this computer ({url})")
        value = ota.upgrade_value(ota.K_ARM if kind == "arm" else ota.K_DSP, url)
        print(f"command logger param 0x50 = {value.decode()}")
    print("while updating, the inverter may stop producing power and will restart at the end;")
    print("do not switch it off. If the transfer breaks, the running firmware stays as it is.")
    if not a.yes:
        print("dry run: nothing sent. Add --yes to start the update.")
        return
    phrase = f"FLASH {kind.upper()}"
    if input(f"type {phrase} to continue: ").strip() != phrase:
        sys.exit("cancelled")
    if a.direct:
        t0 = time.time()

        def report(i: int, total: int) -> None:
            if i == total or i % 25 == 0:
                el = time.time() - t0
                print(f"  block {i}/{total}  {100 * i // total}%  {el / i * (total - i) / 60:.1f} min left", flush=True)
        async with Logger(device, timeout=15) as lg:
            try:
                await inf.direct_transfer(lg, upg, kind, report)
                print("transfer complete; the inverter checks the file")
                await inf.wait_result(lg)
            except inf.FlashError as e:
                sys.exit(f"update failed: {e}")
        print("the inverter accepted the file and restarts to install it")
    else:
        with (server or _Null()):
            async with Logger(device) as lg:
                await lg.set_params([(0x50, value)])
            print("update started; the logger downloads the file and then sends it to the inverter")
            t0, last = time.time(), -1
            while server and server.sent < server.size and time.time() - t0 < 900:
                await asyncio.sleep(5)
                if server.progress != last:
                    last = server.progress
                    print(f"  downloaded {last}%")
                if time.time() - t0 > 120 and not server.requests:
                    sys.exit("the logger never contacted this computer: check Wi-Fi/firewall/IP")
    print("waiting for the inverter to come back with the new firmware (up to 40 minutes)...")
    t0 = time.time()
    await asyncio.sleep(60)
    while time.time() - t0 < 2400:
        v = await _inverter_versions(device)
        if v and v != before:
            print(f"inverter versions now: {v}")
            return
        await asyncio.sleep(30)
    print("versions unchanged after 40 minutes - check the inverter screen / app")


def cmd_fw_pack(a) -> None:
    i = fw.pack(a.payload, a.out)
    print(f"{a.out}: {i.kind} {i.version} size {i.size} CRC32 {'OK' if i.crc_ok else 'BAD'}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="aohai", description=__doc__)
    ap.add_argument("-d", "--device", help="logger name (e.g. WF12345678) or BLE address; default: nearest")
    ap.add_argument("-t", "--timeout", type=float, default=10.0)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="find loggers nearby")
    sub.add_parser("info", help="serial number and firmware versions")
    r = sub.add_parser("read", help="read registers")
    r.add_argument("table", choices=["input", "holding"])
    r.add_argument("start", type=int)
    r.add_argument("count", type=int)
    w = sub.add_parser("write", help="write holding register(s) (dry run without --yes)")
    w.add_argument("addr", type=int)
    w.add_argument("values", type=int, nargs="+")
    w.add_argument("--yes", action="store_true")
    w.add_argument("--force", action="store_true", help="allow registers marked dangerous / unknown")
    bk = sub.add_parser("backup", help="save all inverter settings (holding registers) to a JSON file")
    bk.add_argument("file", nargs="?")
    ac = sub.add_parser("action", help="one-shot commands: reset-stats, factory-reset, battery-wake")
    ac.add_argument("name", choices=["reset-stats", "factory-reset", "battery-wake"])
    ac.add_argument("--yes", action="store_true")
    sub.add_parser("regs", help="list writable settings (use --all for every register)").add_argument("--all", action="store_true")
    g = sub.add_parser("get", help="read settings by name, cloud key or number (default: all safe ones)")
    g.add_argument("keys", nargs="*")
    st = sub.add_parser("set", help="change a setting in physical units (dry run without --yes)")
    st.add_argument("key")
    st.add_argument("value")
    st.add_argument("--raw", action="store_true", help="value is the raw register value")
    st.add_argument("--yes", action="store_true")
    st.add_argument("--force", action="store_true")
    lg = sub.add_parser("logger", help="logger (Wi-Fi/BLE module) parameters").add_subparsers(dest="lcmd", required=True)
    lg.add_parser("params", help="list known parameter tags")
    lgg = lg.add_parser("get", help="read parameters (names or numbers)")
    lgg.add_argument("tags", nargs="*")
    lgs = lg.add_parser("set", help="set one parameter (dry run without --yes)")
    lgs.add_argument("tag")
    lgs.add_argument("value")
    lgs.add_argument("--yes", action="store_true")
    f = sub.add_parser("fw", help="firmware files").add_subparsers(dest="fwcmd", required=True)
    fl = f.add_parser("list", help="known firmware download links")
    fl.add_argument("--cloud", action="store_true", help="also ask the HaiPower cloud for your devices")
    fl.add_argument("--user")
    fl.add_argument("--server", default="eu", help="eu | global | base URL")
    fd = f.add_parser("download", help="download by version, file name or URL into ./firmware")
    fd.add_argument("what")
    fi = f.add_parser("info", help="check header, CRC and type of firmware files")
    fi.add_argument("files", nargs="+")
    fp = f.add_parser("pack", help="add the 20-byte upgrade header to a raw image you built")
    fp.add_argument("payload")
    fp.add_argument("out")
    fs = sub.add_parser("flash", help="update a firmware from a file or catalog version")
    fs.add_argument("file", help="path to a firmware file, or a catalog version/file name")
    fs.add_argument("--unofficial", action="store_true", help="allow a file that is not a known official release")
    fs.add_argument("--yes", action="store_true")
    fs.add_argument("--local", action="store_true", help="serve the file from this computer even if it is official")
    fs.add_argument("--port", type=int, default=0, help="port for the local download server (default: random)")
    fs.add_argument("--direct", action="store_true",
                    help="ARM only: send the file over Bluetooth from this computer instead of letting the logger download it")
    a = ap.parse_args(argv)
    try:
        _dispatch(a)
    except RuntimeError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit("interrupted")


def _dispatch(a) -> None:
    if a.cmd == "regs":
        cmd_regs(a)
        return
    if a.cmd == "fw":
        {"list": cmd_fw_list, "download": cmd_fw_download, "info": cmd_fw_info, "pack": cmd_fw_pack}[a.fwcmd](a)
    elif a.cmd == "flash":
        cmd_flash(a)
    else:
        asyncio.run({"scan": cmd_scan, "info": cmd_info, "read": cmd_read, "write": cmd_write,
                     "logger": cmd_logger,
                     "get": cmd_get, "set": cmd_set,
                     "backup": cmd_backup, "action": cmd_action}[a.cmd](a))


if __name__ == "__main__":
    main()
