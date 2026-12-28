"""HaiPower cloud client (the vendor portal/app backend). See docs/CLOUD_API.md.

Credentials are only used for the login request and are never stored. Writes go through the same safety
checks as Bluetooth writes (see cli.py).
"""
from __future__ import annotations

import hashlib
import json
import struct

import requests

SERVERS = {"eu": "https://eu.aohaidigitalpower.com", "global": "https://cloud.aohaidigitalpower.com"}
MQTT_HOST, MQTT_PORT, MQTT_PATH = "cloud.aohaidigitalpower.com", 8080, "/mqtt"


class CloudError(RuntimeError):
    pass


def md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


class Cloud:
    def __init__(self, user: str, password: str, server: str = "eu") -> None:
        self.base = SERVERS.get(server, server).rstrip("/")
        self.user, self._pw_md5 = user, md5(password)
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": "aohai-ble-tool", "Accept": "application/json",
                               "Referer": self.base + "/"})
        # Same login as the HaiPower app: the session token comes back in the "auth_token" reply header
        # and is sent as the AUTH_USER_TOKEN cookie afterwards.
        resp = self.s.post(self.base + "/auth/appLogin", timeout=15, data={"userName": user, "password": self._pw_md5})
        resp.raise_for_status()
        r = resp.json()
        if r.get("code") != 200:
            raise CloudError(f"login failed: {r.get('msg')}")
        token = resp.headers.get("auth_token")
        if not token or not isinstance(r.get("data"), dict):
            raise CloudError("login failed: unexpected answer")
        self.s.cookies.set("AUTH_USER_TOKEN", token, domain=self.base.split("://", 1)[1].split("/")[0], path="/")
        self.account_id = r["data"]["id"]
        self.s.headers["system_hid"] = str(self.account_id)

    # ---- transport -------------------------------------------------------------------------------

    def _check(self, r: requests.Response):
        r.raise_for_status()
        j = r.json()
        if isinstance(j, dict) and "code" in j and j["code"] != 200:
            raise CloudError(f"{r.request.path_url.split('?')[0]}: {j.get('msg')} (code {j.get('code')})")
        return j.get("data") if isinstance(j, dict) and "data" in j else j

    def get(self, path: str, **params):
        return self._check(self.s.get(self.base + path, params=params, timeout=30))

    def post_json(self, path: str, body: dict):
        return self._check(self.s.post(self.base + path, json=body, timeout=30))

    def post_form(self, path: str, body: dict):
        return self._check(self.s.post(self.base + path, data=body, timeout=30))

    # ---- devices / data --------------------------------------------------------------------------

    def devices(self) -> list[dict]:
        return self.get("/view/device/list", id=0, offset=0, pageNum=1, pageSize=50, type=0)["rows"]

    def device(self, sn: str | None = None) -> dict:
        rows = self.devices()
        if sn:
            rows = [d for d in rows if sn in (d.get("dsn"), d.get("sn"), d.get("csn"))]
        if not rows:
            raise CloudError("no such device in this account" if sn else "no devices in this account")
        if len(rows) > 1 and not sn:
            raise CloudError("several devices in this account; choose one with --sn")
        d = rows[0]
        d.setdefault("dsn", d.get("sn"))
        return d

    def status(self, dsn: str) -> dict:
        return self.get("/view/data/deviceInfo", dsn=dsn)

    def info(self, dsn: str) -> dict:
        return self.get("/view/device/info", sn=dsn)

    def params(self, dsn: str) -> dict:
        return self.get("/view/device/paramsInfo", dsn=dsn)

    def history(self, dsn: str, day: str, page: int = 1, size: int = 100) -> dict:
        return self.get("/view/device/history", dsn=dsn, dateTime=day, offset=(page - 1) * size,
                        pageNum=page, pageSize=size)

    def history_day(self, dsn: str, day: str):
        return self.get("/view/device/historyAll", dsn=dsn, dateTime=day)

    def faults(self, dsn: str, day: str):
        return self.get("/view/device/listFault", sn=dsn, time=day, type=0)

    def upgrade_list(self, csn: str, dsn: str) -> dict:
        """Installed versions and download links offered for this logger (csn) / inverter (dsn)."""
        return self.get("/api/firmware/upgradeList", csn=csn, dsn=dsn)

    # ---- live reads through the logger (the server forwards them to the inverter) -----------------

    def read_registers(self, d: dict, start: int, count: int, holding: bool = True) -> list[int]:
        """Raw Modbus read via the logger. The cloud returns the register words as a hex string."""
        h = self.post_form("/view/hard/multSeek", {"csn": d["csn"], "addr": d.get("addr", 1), "start": start,
                                                   "end": start + count - 1, "type": 3 if holding else 4})
        h = (h or "").strip()
        if len(h) < 4 * count:
            raise CloudError(f"short answer ({len(h)} hex digits for {count} registers)")
        return list(struct.unpack(f">{count}H", bytes.fromhex(h[:4 * count])))

    def read_keys(self, d: dict, keys: list[str]) -> dict:
        return self.post_json("/view/hard/seek", {"csn": d["csn"], "dsn": d["dsn"], "addr": d.get("addr", 1),
                                                  "keyValue": keys})

    def read_time(self, d: dict) -> str:
        return self.get("/view/hard/seekTime", csn=d["csn"], addr=d.get("addr", 1))

    # ---- writes (callers must run the safety checks first) ---------------------------------------

    def write_keys(self, d: dict, pairs: dict[str, int | str]):
        return self.post_json("/view/hard/set", {"csn": d["csn"], "dsn": d["dsn"], "addr": d.get("addr", 1),
                                                 "keyValue": [f"{k}={v}" for k, v in pairs.items()]})

    def write_register(self, d: dict, register: int, value: int):
        return self.post_form("/view/hard/setOneRegister", {"csn": d["csn"], "addr": d.get("addr", 1),
                                                            "register": register, "value": value})

    def write_registers(self, d: dict, pairs: dict[int, int]):
        return self.post_json("/view/hard/setRegister", {"csn": d["csn"], "dsn": d["dsn"], "addr": d.get("addr", 1),
                                                         "keyValue": [f"{r}={v}" for r, v in pairs.items()]})

    # ---- logger parameters (same tag numbers as over Bluetooth, in decimal) ----------------------

    def logger_get(self, csn: str, tag: int):
        return self.get("/view/hard/findLog", csn=csn, register=tag)

    def logger_set(self, csn: str, tag: int, value: str):
        return self.get("/view/hard/setLog", csn=csn, register=tag, value=value)

    # ---- live push (MQTT over secure WebSocket) --------------------------------------------------

    def live(self, csn: str, on_message, seconds: float | None = None) -> None:
        """Subscribe to the live data the portal shows. Needs `pip install paho-mqtt`."""
        try:
            import paho.mqtt.client as mqtt
        except ImportError as e:
            raise CloudError("live data needs paho-mqtt: pip install 'aohai-ble-tool[mqtt]'") from e
        import time
        import uuid
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"aohai_tool_{uuid.uuid4().hex[:10]}",
                        transport="websockets", clean_session=True)
        c.ws_set_options(path=MQTT_PATH)
        c.tls_set()
        c.username_pw_set(self.user, self._pw_md5)

        def on_connect(cl, _u, _f, rc, _p=None):
            if rc != 0:
                raise CloudError(f"MQTT connect refused: {rc}")
            cl.subscribe(csn)

        def on_msg(_cl, _u, msg):
            try:
                on_message(json.loads(msg.payload))
            except ValueError:
                on_message({"raw": msg.payload.decode(errors="replace")})
        c.on_connect, c.on_message = on_connect, on_msg
        try:
            c.connect(MQTT_HOST, MQTT_PORT, keepalive=50)
        except OSError as e:
            raise CloudError(f"MQTT broker {MQTT_HOST}:{MQTT_PORT} not reachable ({e or type(e).__name__})") from e
        if seconds is None:
            c.loop_forever()
        else:
            c.loop_start()
            time.sleep(seconds)
            c.loop_stop()
            c.disconnect()
