"""aohai - command line tool for Aohai-platform inverters over the stock BLE logger."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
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


VERSION_FIELDS = ("version_a", "version_b", "version_c")


def version_field(kind: str, file_version: str | None, installed: dict, cat: list[dict]) -> tuple[str | None, str]:
    """Find the installed version that belongs to the firmware in the file, by its 4-letter family
    (ADBA.., DAAA..). Returns (field, verdict): verdict is "same", "upgrade", "downgrade", "mismatch"
    (the inverter reports versions, but none of this family) or "unknown" (cannot be determined: no
    version in the file name, or the inverter reports no usable versions). With "mismatch" the field is
    the one holding this kind of firmware if a catalog entry tells, else None.
    """
    fv = (file_version or "").upper()
    fam = fv[:4]
    known = len(fam) == 4 and fam.isalpha()
    have = {k: str(installed.get(k) or "").upper() for k in VERSION_FIELDS}
    if known:
        for k, v in have.items():
            if v[:4] == fam:
                try:
                    old, new = int(v[4:6]), int(fv[4:6])
                except ValueError:
                    return k, "unknown"
                return k, "same" if new == old else "upgrade" if new > old else "downgrade"
    families = {str(r["version"])[:4].upper() for r in cat if r.get("kind") == kind}
    field = next((k for k, v in have.items() if v[:4] in families), None)
    readable = any(re.match(r"[A-Z]{4}\d\d", v) for v in have.values())
    return field, "mismatch" if known and readable else "unknown"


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
        notes = [n for i, v in enumerate(vals)
                 for n in check_write(a.addr + i, v, a.force, single=len(vals) == 1)]
    except ValueError as e:
        sys.exit(f"refused: {e}")
    for n in notes:
        print(f"WARNING: {n}")
    await _do_write(a, a.addr, vals)


async def _do_write(a, addr: int, vals: list[int]) -> None:
    from .ble import Logger
    if not a.yes:
        print("dry run: nothing sent. Add --yes to write.")
        return
    want = [v & 0xFFFF for v in vals]   # registers are 16 bit: -1 reads back as 65535
    async with Logger(a.device) as lg:
        before = await lg.read(addr, len(vals), holding=True)
        print(f"current: {before}")
        if before == want:
            print("already set, nothing written")
            return
        if len(vals) == 1:
            await lg.write(addr, vals[0])
        else:
            await lg.write_many(addr, vals)
        after = await lg.read(addr, len(vals), holding=True)
        print(f"read back: {after}")
        if after != want:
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


def _find(key: str) -> dict:
    from .registers import find
    try:
        return find(key)
    except KeyError as e:
        sys.exit(e.args[0])


async def cmd_get(a) -> None:
    from .ble import Logger
    from .registers import HOLDING, fmt
    regs = [_find(k) for k in a.keys] or [r for r in HOLDING.values() if r["safety"] in ("safe", "caution")]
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
    from .registers import check_write, fmt, to_raw
    r = _find(a.key)
    try:
        raw = int(a.value, 0) if a.raw else to_raw(r, float(a.value))
    except (ValueError, OverflowError):
        sys.exit(f"{a.value!r} is not a number")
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
    from .protocol import DANGEROUS_PARAMS, FORCE_PARAMS, LOGGER_PARAMS, RESERVED_PARAMS
    if a.lcmd == "params":
        for t, n in sorted(LOGGER_PARAMS.items()):
            note = ("  (not settable: " + RESERVED_PARAMS[t] + ")" if t in RESERVED_PARAMS
                    else "  (set needs --force)" if t in FORCE_PARAMS else "")
            print(f"0x{t:02x}  {n}{note}")
        return
    try:
        tags = [_tag(x) for x in ([a.tag] if a.lcmd == "set"
                                  else a.tags or ["version", "serial", "server", "server_port", "time", "wifi_ssid"])]
    except ValueError:
        sys.exit("unknown logger parameter (see `aohai logger params`; numbers like 0x15 also work)")
    if a.lcmd == "get":
        async with Logger(a.device) as lg:
            vals = await lg.get_params(tags)
        for t in tags:
            v = vals.get(t, b"")
            print(f"0x{t:02x} {LOGGER_PARAMS.get(t, ''):22} {v.decode('utf-8', 'replace')}")
        return
    tag, value = tags[0], a.value.encode()
    print(f"set logger param 0x{tag:02x} ({LOGGER_PARAMS.get(tag, '?')}) = {a.value!r}")
    if tag in RESERVED_PARAMS:
        sys.exit(f"refused: logger parameter 0x{tag:02x} is {RESERVED_PARAMS[tag]}")
    if tag in FORCE_PARAMS and not a.force:
        sys.exit(f"refused: logger parameter 0x{tag:02x} ({LOGGER_PARAMS.get(tag, '?')}) changes the logger's "
                 "identity or connectivity, wipes data or touches the update state; use --force if you are sure")
    if not a.yes:
        print("dry run: nothing sent. Add --yes to send."
              + ("  WARNING: this parameter reboots, wipes or changes connectivity." if tag in DANGEROUS_PARAMS else ""))
        return
    async with Logger(a.device) as lg:
        await lg.set_params([(tag, value)])
        if tag not in (0x20, 0x23):
            print("read back:", (await lg.get_params([tag])).get(tag, b"").decode("utf-8", "replace"))


def _cloud_login(a):
    from .cloud import Cloud
    user = getattr(a, "user", None) or os.environ.get("AOHAI_USER") or input("HaiPower login: ")
    pw = os.environ.get("AOHAI_PASSWORD") or getpass.getpass("HaiPower password: ")
    return Cloud(user, pw, a.server)


def _show(x) -> None:
    print(json.dumps(x, ensure_ascii=False, indent=2))


def cmd_cloud(a) -> None:
    import datetime
    from .cloud import CloudError
    from .protocol import FORCE_PARAMS, LOGGER_PARAMS, RESERVED_PARAMS
    from .registers import check_write, fmt, to_raw
    today = datetime.date.today().isoformat()
    # refuse unsafe writes before asking for a password
    if a.ccmd in ("set", "write"):
        if a.ccmd == "set":
            r = _find(a.key)
            try:
                raw = int(a.value, 0) if a.raw else to_raw(r, float(a.value))
            except (ValueError, OverflowError):
                sys.exit(f"{a.value!r} is not a number")
            addr, label = r["addr"], f"{r['name']} (holding {r['addr']}) = {fmt(r, raw)}"
        else:
            try:
                addr, raw = int(a.addr, 0), int(a.value, 0)
            except ValueError:
                sys.exit("register and value must be numbers")
            label = f"holding {addr}"
        print(f"cloud write {label}  [raw {raw}]")
        try:
            for n in check_write(addr, raw, a.force):
                print(f"WARNING: {n}")
        except ValueError as e:
            sys.exit(f"refused: {e}")
        if not a.yes:
            print("dry run: nothing sent. Add --yes to send it through the cloud.")
            return
    if a.ccmd == "logger" and a.lcmd == "set":
        tag = _tag(a.tag)
        print(f"cloud set logger param 0x{tag:02x} ({LOGGER_PARAMS.get(tag, '?')}) = {a.value!r}")
        if tag in RESERVED_PARAMS:
            sys.exit(f"refused: logger parameter 0x{tag:02x} is {RESERVED_PARAMS[tag]}")
        if tag in FORCE_PARAMS and not a.force:
            sys.exit(f"refused: logger parameter 0x{tag:02x} changes the logger's identity or connectivity, "
                     "wipes data or touches the update state; use --force if you are sure")
        if not a.yes:
            print("dry run: nothing sent. Add --yes to send it through the cloud.")
            return
    try:
        c = _cloud_login(a)
        if a.ccmd == "devices":
            for d in c.devices():
                print(f"inverter {d.get('dsn') or d.get('sn')}  logger {d.get('csn')}  "
                      f"addr {d.get('addr', 1)}  {d.get('deviceName') or d.get('name') or ''}")
            return
        d = c.device(a.sn)
        if a.ccmd == "status":
            _show(c.status(d["dsn"]))
        elif a.ccmd == "info":
            _show(c.info(d["dsn"]))
        elif a.ccmd == "params":
            _show(c.params(d["dsn"]))
        elif a.ccmd == "history":
            _show(c.history_day(d["dsn"], a.day or today))
        elif a.ccmd == "faults":
            _show(c.faults(d["dsn"], a.day or today))
        elif a.ccmd == "read":
            vals = c.read_registers(d, a.start, a.count, holding=not a.input)
            for i, v in enumerate(vals):
                print(f"{a.start + i:5}  {v:6}  0x{v:04x}")
        elif a.ccmd == "get":
            _show(c.read_keys(d, a.keys))
        elif a.ccmd == "time":
            print(c.read_time(d))
        elif a.ccmd in ("set", "write"):
            _show(c.write_register(d, addr, raw & 0xFFFF))
            print("sent; read back:", c.read_registers(d, addr, 1)[0])
        elif a.ccmd == "logger":
            if a.lcmd == "get":
                for t in (_tag(x) for x in a.tags):
                    print(f"0x{t:02x} {LOGGER_PARAMS.get(t, ''):22} {c.logger_get(d['csn'], t)}")
            else:
                _show(c.logger_set(d["csn"], tag, a.value))
        elif a.ccmd == "live":
            print(f"live data for logger {d['csn']} (Ctrl-C to stop)", flush=True)
            c.live(d["csn"], lambda m: print(json.dumps(m, ensure_ascii=False), flush=True), a.seconds)
    except CloudError as e:
        sys.exit(str(e))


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
    url, cat = a.what, catalog()
    if url.startswith(("http://", "https://")):
        entry = next((r for r in cat if r["url"] == url), None)
    else:
        entry = next((r for r in cat if a.what.lower() in (r["version"].lower(), Path(r["url"]).name.lower())), None)
        if not entry:
            sys.exit(f"{a.what}: not in catalog; pass a full URL")
        url = entry["url"]
    CACHE.mkdir(parents=True, exist_ok=True)
    dst = CACHE / Path(url.split("?")[0]).name
    tmp = dst.with_name(dst.name + ".part")
    try:
        try:
            with requests.get(url, stream=True, timeout=30) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
        except requests.RequestException as e:
            sys.exit(f"download failed: {e}")
        data = tmp.read_bytes()
        # Checked before the file gets its final name, so a bad download never lands in the cache.
        if entry and entry.get("size") not in (None, len(data)):
            sys.exit(f"download refused: size {len(data)} differs from the catalog ({entry['size']}); nothing saved")
        if entry and entry.get("sha256") and fw.sha256(data) != entry["sha256"]:
            sys.exit("download refused: SHA-256 differs from the catalog; nothing saved")
        try:
            info = fw.inspect(dst, data)
        except ValueError as e:
            sys.exit(f"download refused: {e}; nothing saved")
        if not info.ok:
            sys.exit("download refused: the file failed validation (length / CRC32 / type); nothing saved")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"{dst}  {info.kind} {info.version}  CRC OK" + ("  matches the catalog (size, SHA-256)" if entry else ""))


def cmd_fw_info(a) -> None:
    bad = False
    for p in a.files:
        try:
            i = fw.inspect(p)
        except (OSError, ValueError) as e:
            print(f"{p}\n  cannot check: {e}")
            bad = True
            continue
        print(f"{p}\n  kind {i.kind}  version {i.version}  size {i.size}  "
              f"length {'OK' if i.length_ok else 'BAD'}  CRC32 {'OK' if i.crc_ok else 'BAD'}")
        for n in i.notes:
            print(f"  {n}")
    if bad:
        sys.exit(1)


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


def preflight(path: Path, data: bytes, unofficial: bool) -> tuple[fw.FirmwareInfo, dict | None]:
    try:
        info = fw.inspect(path, data)
    except ValueError as e:
        sys.exit(f"refused: {path}: {e}")
    print(f"file    {path}")
    print(f"type    {info.kind}   version {info.version}   size {info.size}")
    print(f"header  length {'OK' if info.length_ok else 'BAD'}   CRC32 {'OK' if info.crc_ok else 'BAD'}")
    if not info.ok:
        sys.exit("refused: the file failed validation")
    off = fw.official(data, catalog())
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


def _local_server(data: bytes, name: str, ip: str | None, port: int):
    """HTTP server for the file, listening only on this computer's address towards the logger."""
    from .ota import RangeServer, local_ip_towards
    try:
        host = local_ip_towards(ip)
    except OSError as e:
        sys.exit(f"cannot serve the file from this computer: no route to the logger (its IP: {ip or 'none'}): {e}")
    try:
        return RangeServer(data, name, host, port)
    except OSError as e:
        sys.exit(f"cannot start the download server on {host}:{port}: {e}")


def _upgrade_value(k: int, url: str) -> bytes:
    from .ota import upgrade_value
    try:
        return upgrade_value(k, url)
    except ValueError as e:
        sys.exit(f"refused: {e}")


async def _start_upgrade(device: str, value: bytes) -> None:
    """Send logger parameter 0x50. A lost reply is not an error: the logger may already be downloading."""
    from .ble import Logger
    async with Logger(device) as lg:
        try:
            await lg.set_params([(0x50, value)])
        except asyncio.TimeoutError:
            print("no answer to the update command - the logger may have started anyway; watching")


async def flash_logger(a, path: Path, data: bytes, info, off: dict | None) -> None:
    import time
    from .ble import Logger
    from . import ota
    try:
        ota.check_logger_image(data)
    except ValueError as e:
        sys.exit(f"refused: {e}")
    async with Logger(a.device) as lg:
        p = await lg.get_params([0x15, 0x0E, 0x38])
        device = lg.name.decode()
    before = p.get(0x15, b"").decode(errors="replace")
    ip = p.get(0x0E, b"").decode(errors="replace") or None
    print(f"logger  {device}  firmware {before}  ip {ip}  wifi {p.get(0x38, b'').decode(errors='replace')}")
    server = None
    if off is not None and not a.local:
        url = off["url"]
        print(f"the logger will download the file itself from {url}")
    else:
        server = _local_server(data, path.name, ip, a.port)
        url = server.url()
        print(f"the logger will download the file from this computer: {url}")
        print("(the logger must reach this computer over Wi-Fi; allow incoming connections in the firewall)")
    value = _upgrade_value(ota.K_LOGGER, url)
    print(f"command: logger param 0x50 = {value.decode()}")
    if not a.yes:
        if server:
            server.close()
        print("dry run: nothing sent. Add --yes to start the update.")
        return
    if off is None and input(f"unofficial firmware for logger {device}: type FLASH LOGGER to continue: "
                             ).strip() != "FLASH LOGGER":
        sys.exit("cancelled")
    with (server or _Null()):       # the server stays up for the whole wait
        await _start_upgrade(device, value)
        print("update started; the logger stops answering over BLE while it downloads")
        t0, last, seen = time.time(), -1, None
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
            if not v:
                continue
            seen = v
            if v == info.version == before:
                print(f"logger answers: firmware {v} - the same version as before, so the version "
                      "cannot confirm that the update was installed")
                return
            if v != before:
                print(f"logger updated: firmware {v} (was {before})")
                return
        if seen:
            sys.exit(f"versions unchanged: the logger still runs {seen} after 15 minutes - "
                     "the update does not seem to have been installed")
        if server and server.sent < server.size:
            sys.exit(f"the logger downloaded only {server.progress}% in 15 minutes; it keeps the old firmware")
        sys.exit("no answer from the logger after 15 minutes; it keeps the old firmware if the update failed")


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False


def cmd_flash(a) -> None:
    path = resolve_file(a.file)
    try:
        data = path.read_bytes()    # read once: the bytes that are checked are the bytes that are sent
    except OSError as e:
        sys.exit(f"cannot read {path}: {e}")
    info, off = preflight(path, data, a.unofficial)
    if info.kind == "dsp" and not off:
        sys.exit("refused: only official DSP (power stage) firmware can be flashed")
    if info.kind == "logger":
        if a.direct:
            sys.exit("refused: --direct is only for inverter ARM firmware; "
                     "the logger always downloads its own firmware over Wi-Fi")
        asyncio.run(flash_logger(a, path, data, info, off))
        return
    asyncio.run(flash_inverter(a, path, data, info, off))


async def _inverter_versions(device: str | None, status: dict | None = None) -> dict | None:
    """Firmware versions over BLE, or None. If `status` is given, holding 67 (update status) is stored in it."""
    from .ble import Logger
    try:
        async with Logger(device, timeout=8) as lg:
            h = await lg.read(0, 70, holding=True)
            if status is not None:
                status["reg67"] = h[67]
            return versions_from_holding(h)
    except Exception:
        return None


UPDATE_MODE_NOTE = ("The logger stays in update mode (no data for the cloud / Home Assistant) until it reboots "
                    "itself within an hour; to end that now: aohai logger set reboot 1 --yes")
UNTOUCHED = ("The running firmware is untouched: the inverter installs nothing unless the whole file arrived "
             "and its checksum matched.\n" + UPDATE_MODE_NOTE)
RESTARTING = ("no final status seen: the inverter is probably restarting to install the firmware.\n"
              "Do NOT power it off. The versions are checked below.")


async def _direct(device: str, upg: bytes, kind: str) -> None:
    """Send the file over Bluetooth and watch the result. Exits unless the file was (or may have been) accepted."""
    import time
    from bleak.exc import BleakError
    from .ble import Logger
    from .protocol import ModbusError
    from . import inverter_flash as inf
    t0 = time.time()

    def report(i: int, total: int) -> None:
        if i == total or i % 10 == 0:
            el = time.time() - t0
            print(f"  sent block {i}/{total}  {100 * i // total}%  {i / el:.1f} KB/s  "
                  f"{el / i * (total - i) / 60:.1f} min left", flush=True)

    stage = "connect"
    try:
        async with Logger(device, timeout=15) as lg:
            stage = "transfer"
            await inf.direct_transfer(lg, upg, kind, report, end=False)
            stage = "result"                    # from here on the inverter may be installing
            await inf.send_end(lg)
            print("transfer complete; the inverter checks the file")
            if kind == "dsp":
                print("the ARM checks the file and then programs the DSP (power stage); this takes a few minutes")
            status = await inf.wait_result(lg, kind=kind)
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\ninterrupted. " + (UNTOUCHED if stage != "result" else RESTARTING), file=sys.stderr)
        raise
    except (RuntimeError, BleakError, asyncio.TimeoutError, ValueError, ModbusError, OSError) as e:
        if stage == "connect":
            sys.exit(f"could not connect to the logger, nothing was sent: {e}")
        if stage == "transfer":
            sys.exit(f"transfer stopped: {e!s}\n{UNTOUCHED}")
        if isinstance(e, inf.FlashError):       # error code >= 200
            sys.exit(f"the inverter rejected the file: {e}\n{UPDATE_MODE_NOTE}")
        print(f"connection lost while waiting for the result ({e!r})")
        status = "unknown"
    if status == "ok":
        print("the inverter accepted the file (status 100) and restarts to install it; do not switch it off")
    else:
        print(RESTARTING)


async def flash_inverter(a, path: Path, data: bytes, info, off: dict | None) -> None:
    import time
    from .ble import Logger
    from . import inverter_flash as inf, ota
    kind = info.kind
    if kind not in ("arm", "dsp"):
        sys.exit(f"refused: cannot tell whether {path.name} is ARM or DSP firmware")
    _, n, _ = inf.split(data)
    async with Logger(a.device) as lg:
        device, mtu = lg.name.decode(), lg.mtu
        before = versions_from_holding(await lg.read(0, 70, holding=True))
        try:    # the logger IP is only needed when this computer serves the file
            prm = await asyncio.wait_for(lg.get_params([0x0E]), 10)
        except asyncio.TimeoutError:
            prm = {}
    ip = prm.get(0x0E, b"").decode(errors="replace") or None
    print(f"logger  {device}")
    print(f"inverter versions now: {before}")
    filev = (info.version or "").upper()[:6]
    field, verdict = version_field(kind, info.version, before, catalog())
    if verdict == "mismatch":
        msg = (f"the file is {filev} but the inverter runs "
               f"{before[field] if field else ' / '.join(before[k] for k in VERSION_FIELDS)}: "
               "another firmware family, probably for another model")
        if not a.force:
            sys.exit(f"refused: {msg}. Use --force only if you are sure.")
        print(f"WARNING: {msg}")
    elif verdict == "unknown":
        print(f"WARNING: cannot tell which installed version is the {kind.upper()} firmware, so the file "
              f"({info.version or 'version unknown'}) cannot be compared with it. Make sure it is for this model.")
    elif verdict == "downgrade":
        print(f"WARNING: downgrade - installed {before[field]}, file {filev}")
    elif verdict == "same":
        print(f"note: {before[field]} is already installed")
    print(f"target  {kind.upper()}  {n} bytes = {(n + 1023) // 1024} blocks of 1 KB")
    server = None
    if a.direct:
        if mtu < 100:
            sys.exit(f"refused: this Bluetooth connection has an MTU of {mtu} bytes; --direct needs at least 100 "
                     "(1 KB blocks would take far too long). Drop --direct to let the logger download the file.")
        print("method  direct: this computer sends the file over Bluetooth (logger Modbus passthrough)")
        print("        keep the computer close to the logger; the transfer takes roughly 10-30 minutes")
    else:
        if off is not None and not a.local:
            url = off["url"]
            print(f"method  logger: the logger downloads {url} and sends it to the inverter")
        else:
            server = _local_server(data, path.name, ip, a.port)
            url = server.url()
            print(f"method  logger: the logger downloads the file from this computer ({url})")
        value = _upgrade_value(ota.K_ARM if kind == "arm" else ota.K_DSP, url)
        print(f"command logger param 0x50 = {value.decode()}")
    print("while updating, the inverter may stop producing power and will restart at the end;")
    print("do not switch it off. If the transfer breaks, the running firmware stays as it is.")
    if not a.yes:
        if server:
            server.close()
        print("dry run: nothing sent. Add --yes to start the update.")
        return
    phrase = f"FLASH {kind.upper()}"
    if input(f"logger {device}: type {phrase} to continue: ").strip() != phrase:
        sys.exit("cancelled")
    with (server or _Null()):       # the server stays up until the wait below ends
        if a.direct:
            await _direct(device, data, kind)
        else:
            await _start_upgrade(device, value)
            print("update started; the logger downloads the file and then sends it to the inverter")
        print("waiting for the inverter to come back with the new firmware (up to 40 minutes)...")
        t0, last, polled, v = time.time(), -1, 0.0, None
        while time.time() - t0 < 2400:
            await asyncio.sleep(5)
            el = time.time() - t0
            if server:
                if server.progress != last:
                    last = server.progress
                    print(f"  downloaded {last}%")
                if el > 120 and not server.requests:
                    sys.exit("the logger never contacted this computer: check Wi-Fi/firewall/IP")
                if server.sent < server.size and el < 900:
                    continue
            if el < 60 or time.time() - polled < 30:
                continue
            polled = time.time()
            st: dict = {}
            nv = await _inverter_versions(device, st)
            if nv is None:
                print(f"  [{el / 60:.0f} min] no answer over Bluetooth: the logger is busy "
                      "(sending the file to the inverter) or the inverter is restarting", flush=True)
            else:
                r = st.get("reg67")
                txt = ("idle - the logger is still downloading the file, or nothing was sent yet"
                       if r == inf.ST_IDLE else inf.describe(r) if r >= inf.ST_ERROR else f"{r}")
                print(f"  [{el / 60:.0f} min] inverter answers, update status (reg 67) = {r}: {txt}", flush=True)
                if r >= inf.ST_ERROR:
                    sys.exit(f"the inverter rejected the file: {inf.describe(r)}; the old firmware keeps running")
            v = nv or v
            if not v:
                continue
            hit = field or next((k for k in VERSION_FIELDS if filev and v[k].upper()[:6] == filev), None)
            if hit and v[hit].upper()[:6] == filev:
                if verdict == "same":
                    print(f"inverter versions now: {v}\n{kind.upper()} firmware is {v[hit]}, the same version "
                          "as before, so the version cannot confirm that the update was installed")
                else:
                    print(f"inverter versions now: {v}\nupdate done: {kind.upper()} firmware is {v[hit]} "
                          f"(was {before[hit]})")
                return
            if not field and v != before:
                print(f"inverter versions changed: {v}\ncannot match them to the file ({info.version}); "
                      "check the inverter screen / app")
                return
    if v is None:
        sys.exit("no answer from the inverter for 40 minutes - check the inverter screen / app")
    if v == before:
        sys.exit(f"versions unchanged after 40 minutes ({v}): the update was not installed - "
                 "check the inverter screen / app")
    sys.exit(f"unexpected versions after 40 minutes: {v} (expected {kind.upper()} {filev}) - "
             "check the inverter screen / app")


def cmd_fw_pack(a) -> None:
    try:
        i = fw.pack(a.payload, a.out)
    except (OSError, ValueError) as e:
        sys.exit(f"cannot pack: {e}")
    print(f"{a.out}: {i.kind} {i.version} size {i.size} CRC32 {'OK' if i.crc_ok else 'BAD'}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="aohai", description=__doc__)
    ap.add_argument("-d", "--device", help="logger name (e.g. WF12345678) or BLE address; default: the only logger in range")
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
    lgs.add_argument("--force", action="store_true",
                     help="allow parameters that change identity / connectivity or wipe data")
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
                    help="send the file over Bluetooth from this computer (as the HaiPower app does) instead of letting the logger download it")
    fs.add_argument("--force", action="store_true",
                    help="inverter: flash although the file's version family differs from the installed firmware")
    cl = sub.add_parser("cloud", help="the same through the HaiPower cloud (needs your account)")
    cl.add_argument("--user", help="HaiPower login (or $AOHAI_USER); password from $AOHAI_PASSWORD or prompt")
    cl.add_argument("--server", default="eu", help="eu (default), global, or a base URL")
    cl.add_argument("--sn", help="inverter or logger serial when the account has several devices")
    cs = cl.add_subparsers(dest="ccmd", required=True)
    cs.add_parser("devices", help="devices in the account")
    cs.add_parser("status", help="live summary (power, SOC, energy counters)")
    cs.add_parser("info", help="detailed live values")
    cs.add_parser("params", help="all settings as the portal shows them")
    for n, h in (("history", "one day of 5-minute records"), ("faults", "fault log of a day")):
        x = cs.add_parser(n, help=h)
        x.add_argument("day", nargs="?", help="YYYY-MM-DD (default: today)")
    x = cs.add_parser("read", help="read registers live through the logger")
    x.add_argument("start", type=int)
    x.add_argument("count", type=int, nargs="?", default=1)
    x.add_argument("--input", action="store_true", help="input registers instead of holding")
    x = cs.add_parser("get", help="read settings by cloud key, live")
    x.add_argument("keys", nargs="+")
    cs.add_parser("time", help="inverter clock, live")
    x = cs.add_parser("set", help="change a setting (same checks as `aohai set`)")
    x.add_argument("key"); x.add_argument("value")
    x.add_argument("--raw", action="store_true"); x.add_argument("--yes", action="store_true")
    x.add_argument("--force", action="store_true")
    x = cs.add_parser("write", help="write a raw holding register (same checks as `aohai write`)")
    x.add_argument("addr"); x.add_argument("value")
    x.add_argument("--yes", action="store_true"); x.add_argument("--force", action="store_true")
    x = cs.add_parser("logger", help="logger parameters through the cloud")
    ls = x.add_subparsers(dest="lcmd", required=True)
    y = ls.add_parser("get"); y.add_argument("tags", nargs="+")
    y = ls.add_parser("set"); y.add_argument("tag"); y.add_argument("value")
    y.add_argument("--yes", action="store_true"); y.add_argument("--force", action="store_true")
    x = cs.add_parser("live", help="live data pushed by the cloud (MQTT; needs paho-mqtt)")
    x.add_argument("--seconds", type=float, help="stop after N seconds")
    a = ap.parse_args(argv)
    try:
        _dispatch(a)
    except RuntimeError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit("interrupted")
    except asyncio.TimeoutError:
        sys.exit("no answer from the logger (timeout)")
    except Exception as e:
        from .protocol import ModbusError
        if isinstance(e, ModbusError):
            sys.exit(f"the inverter refused the request: {e}")
        if type(e).__module__.split(".")[0] == "bleak":
            sys.exit(f"Bluetooth error: {e}")
        raise


def _dispatch(a) -> None:
    if a.cmd == "regs":
        cmd_regs(a)
        return
    if a.cmd == "fw":
        {"list": cmd_fw_list, "download": cmd_fw_download, "info": cmd_fw_info, "pack": cmd_fw_pack}[a.fwcmd](a)
    elif a.cmd == "flash":
        cmd_flash(a)
    elif a.cmd == "cloud":
        cmd_cloud(a)
    else:
        asyncio.run({"scan": cmd_scan, "info": cmd_info, "read": cmd_read, "write": cmd_write,
                     "logger": cmd_logger,
                     "get": cmd_get, "set": cmd_set,
                     "backup": cmd_backup, "action": cmd_action}[a.cmd](a))


if __name__ == "__main__":
    main()
