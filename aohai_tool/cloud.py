"""Minimal read-only HaiPower cloud client, only used to look up firmware download links."""
from __future__ import annotations

import base64
import hashlib
import json

import requests

SERVERS = {"eu": "https://eu.aohaidigitalpower.com", "global": "https://cloud.aohaidigitalpower.com"}


class Cloud:
    def __init__(self, user: str, password: str, server: str = "eu") -> None:
        self.base = SERVERS.get(server, server)
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": "aohai-ble-tool", "Accept": "application/json",
                               "Referer": self.base + "/"})
        self.s.get(self.base + "/auth/getCode", timeout=15).raise_for_status()
        jwt = self.s.cookies.get("cookie_check_code")
        code = json.loads(base64.urlsafe_b64decode(jwt.split(".")[1] + "=="))["user_id"]
        r = self.s.post(self.base + "/auth/doLogin", timeout=15, data={
            "code": str(code), "userName": user,
            "password": hashlib.md5(password.encode()).hexdigest()}).json()
        if r.get("code") != 200:
            raise RuntimeError(f"login failed: {r.get('msg')}")
        self.s.headers["system_hid"] = str(r["data"]["id"])

    def get(self, path: str, **params) -> dict:
        r = self.s.get(self.base + path, params=params, timeout=20)
        r.raise_for_status()
        return r.json()

    def devices(self) -> list[dict]:
        return self.get("/view/device/list", id=0, offset=0, pageNum=1, pageSize=50, type=0)["data"]["rows"]

    def upgrade_list(self, csn: str, dsn: str) -> dict:
        """Installed versions and download links offered for this logger (csn) / inverter (dsn)."""
        return self.get("/api/firmware/upgradeList", csn=csn, dsn=dsn)["data"]
