"""Register map lookup and write safety checks."""
from __future__ import annotations

import json
from importlib import resources

_DATA = json.loads(resources.files("aohai_tool").joinpath("registers.json").read_text())
HOLDING = {r["addr"]: r for r in _DATA["holding"]}
INPUT = {r["addr"]: r for r in _DATA["input"]}
# Never written by `set`/`write`, even with --force: firmware update control and service commands.
BLOCKED = {65: "service commands - use `aohai action reset-stats|factory-reset`; erase-calibration (0xA5) "
               "and full reset incl. grid code (0xB0) are never sent",
           150: "resets the working-mode / EMS settings",
           660: "loads default grid-code settings",
           10001: "hardware pulse",
           66: "firmware update target (used only by `aohai flash`)"}


def find(key: str) -> dict:
    k = key.lower()
    if k.isdigit():
        a = int(k)
        return HOLDING.get(a) or {"addr": a, "name": f"reg{a}", "scale": 1, "unit": None, "rw": "?",
                                  "min": None, "max": None, "cloud_key": None, "safety": "dangerous"}
    for r in HOLDING.values():
        if k in (str(r["name"]).lower(), str(r.get("cloud_key") or "").lower()):
            return r
    raise KeyError(f"unknown register {key!r} (see `aohai regs --all`)")


def to_raw(r: dict, value: float) -> int:
    return round(value / (r.get("scale") or 1))


def fmt(r: dict, raw: int) -> str:
    s = r.get("scale") or 1
    v = raw * s
    u = r.get("unit") or ""
    return f"{v:g} {u}".strip() if s != 1 else f"{raw} {u}".strip()


def check_write(addr: int, raw: int, force: bool) -> list[str]:
    """Return problems; raises ValueError for things that are never allowed."""
    if addr in BLOCKED:
        raise ValueError(f"register {addr} is blocked: {BLOCKED[addr]}")
    r = HOLDING.get(addr)
    if r is None:
        if not force:
            raise ValueError(f"register {addr} is not in the map; use --force if you really know it")
        return [f"register {addr} is not in the map"]
    if r["rw"] == "RO":
        raise ValueError(f"register {addr} ({r['name']}) is read-only")
    if r["min"] is not None and r["max"] is not None and not r["min"] <= raw <= r["max"]:
        raise ValueError(f"raw value {raw} outside firmware limits {r['min']}..{r['max']} for {r['name']}")
    notes = []
    if r["safety"] == "dangerous":
        if not force:
            raise ValueError(f"register {addr} ({r['name']}) is marked dangerous; use --force to write it")
        notes.append("dangerous register")
    elif r["safety"] == "caution":
        notes.append("caution: check docs/PROTOCOL.md before changing this")
    if addr == 231 and raw == 0:
        notes.append("this switches the logger's Bluetooth OFF - you will lose BLE access")
    if addr == 0 and raw & 0xFF == 0:
        notes.append("this switches the inverter output OFF (standby)")
    return notes


# Named one-shot actions (register, value). Each one is sent only through `aohai action`.
ACTIONS = {
    "reset-stats": (65, 0x01, "clear the energy counters / statistics"),
    "factory-reset": (65, 0xA0, "restore factory settings (calibration and statistics are kept)"),
    "battery-wake": (134, 165, "ask the inverter to wake a sleeping battery (BMS)"),
}
# Ranges saved by `aohai backup` (start, count). Blocks the inverter rejects are skipped.
BACKUP_RANGES = [(0, 125), (125, 125), (250, 125), (375, 125), (500, 120), (620, 80),
                 (2000, 125), (2125, 100), (3000, 107), (3107, 20), (5000, 30), (6000, 30)]
