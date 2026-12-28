# HaiPower cloud API

The backend of the HaiPower web portal and app used by Aohai-platform inverters. Unofficial description;
the vendor may change it at any time. `aohai cloud ...` implements the parts marked **tool**.

Servers: `https://eu.aohaidigitalpower.com` (Europe) and `https://cloud.aohaidigitalpower.com` (global).
All endpoints below are relative to the server.

## Conventions

- Responses are JSON `{"code": 200, "msg": "...", "data": ...}`. Any other `code` is an error, e.g.
  `400 "Device Off line"` when the logger is not connected.
- Three request styles: **GET** (query string), **JSON** (POST, `application/json` body) and **FORM**
  (POST, `application/x-www-form-urlencoded`).
- Identifiers: `dsn` = inverter serial, `csn` = logger serial (`WF...`), `addr` = Modbus address of the
  inverter behind the logger (usually 1). Get them from `/view/device/list`.
- "Live" endpoints are forwarded by the server to the logger and on to the inverter; they only work while
  the logger is online and take a few seconds. Everything else is served from the cloud database.

## Login

The tool logs in the same way as the HaiPower app:

1. `FORM /auth/appLogin` with `userName` and `password` = **lowercase hex MD5 of the password**. The reply
   carries the session token in the response header `auth_token`, and `data.id` (account id).
2. Send the token as the cookie `AUTH_USER_TOKEN=<token>` and the header `system_hid: <data.id>` on every
   following request. An answer with `code` 401 or 501 means the session has ended: log in again.

A wrong password is answered with the number of remaining attempts, so do not retry a rejected login in a loop.

The web portal uses `/auth/getCode` (CAPTCHA image) + `/auth/doLogin` with the typed CAPTCHA characters
in `code`; the tool does not use that login.

Other auth endpoints: `/auth/lanList`, `/auth/countryList2`, `/auth/getEmailCode`,
`/auth/getPhoneCode`, `/auth/rege` / `/auth/regp` (register by e-mail / phone), `/auth/resetEmail`,
`/auth/resetPhone`, `/auth/clear` (delete account), `/auth/doWebLogin1` (demo plant login).

## Devices and data

| Endpoint | Style | Parameters | Returns | |
| --- | --- | --- | --- | --- |
| `/view/device/list` | GET | `id=0 offset pageNum pageSize type=0` | `data.rows[]`: `dsn`/`sn`, `csn`, `addr`, model, status | **tool** `devices` |
| `/view/data/deviceInfo` | GET | `dsn` | live summary: `soc`, `pvPower`, `ppv1`, `pcharge`/`pdischarge`, `loadPower`, `epsPower`, grid import/export, today/total energy counters, `onoff`, `errorStatus`, `warnStatus`, `lastTime` | **tool** `status` |
| `/view/device/info` | GET | `sn` (= dsn) | `invInfo` (model, versions) + `invData` (detailed values) | **tool** `info` |
| `/view/device/paramsInfo` | GET | `dsn` [`status`] | all settings by cloud key (`onOff`, `batteryType`, `offLineLoadFirstStopSoc`, `periodTime1`, ...; `m3versionName` = ARM version) | **tool** `params` |
| `/view/device/history` | GET | `dsn dateTime offset pageNum pageSize` | paged 5-minute records of a day | |
| `/view/device/historyAll` | GET | `dsn dateTime` (YYYY-MM-DD) | all records of a day | **tool** `history` |
| `/view/device/parameters` | GET | `dsn fields dateTime` | chosen fields over a day (charts) | |
| `/view/device/listFault` | GET | `sn` (empty = all devices) `time` (YYYY-MM-DD) `type=0` | fault / warning log of a day | **tool** `faults` |
| `/view/device/listFault2` | GET | `dsn time dtype type wtype pageNum pageSize` | paged fault / warning history (day, month or year) | |
| `/view/device/listSafty` | GET | - | grid-code (safety standard) list | |
| `/view/device/logList` | GET | `csn id=0 pageNum pageSize` | logger record (data interval and other logger settings) | |
| `/view/device/slaveList` | GET | `dsn` | parallel units | |
| `/view/device/clist` | GET | `siteId dsn pageNum pageSize` | devices of a plant | |
| `/view/device/reset` | JSON | `dsn` | "Reset" button of the device settings (asks for confirmation); effect not confirmed | |
| `/view/device/delete` (GET `dsn`), `/view/device/deleteLog` (GET `csn`) | | | remove an inverter / a logger from the account | |
| `/view/device/addGroup`, `getGroup`, `deleteGroup` | | | device groups | |
| `/view/device/ai`, `aiIncome`, `updateProcess` | | | vendor "AI" scheduling plans | |
| `/view/data/chart`, `chartPower`, `realPower`, `vdata`, `deviceList`, `v2/income` | | | portal charts and overviews | |
| `/api/firmware/upgradeList` | GET | `csn dsn` | installed versions (`m3versionName` ARM, `fwName` DSP, `firmwareVersion` logger) and offered firmware URLs | **tool** `fw list --cloud` |

## Live reads (through the logger)

| Endpoint | Style | Parameters | Returns | |
| --- | --- | --- | --- | --- |
| `/view/hard/multSeek` | FORM | `csn addr start end type` (`type=3` holding) | register words as one hex string, 4 hex digits per register | **tool** `read` |
| `/view/hard/seek` | JSON | `csn dsn addr keyValue: ["key", ...]` | current values of the given cloud keys | **tool** `get` |
| `/view/hard/seekTime` | GET | `csn addr` | inverter clock | **tool** `time` |
| `/view/hard/findLog` | GET | `csn register` = logger parameter tag (decimal) | `{"value": ...}` | **tool** `logger get` |

Input registers (`type=4`) are not confirmed.

## Writes

All writes go to the inverter through the logger. The tool applies the same checks as for Bluetooth
writes (blocked registers, firmware limits, `--force`, `--yes`).

| Endpoint | Style | Parameters | |
| --- | --- | --- | --- |
| `/view/hard/set` | JSON | `csn dsn addr keyValue: ["cloudKey=value", ...]` | |
| `/view/hard/setOneRegister` | FORM | `csn addr register value` | **tool** `set`, `write` |
| `/view/hard/setRegister` | JSON | `csn dsn addr keyValue: ["register=value", ...]` (the portal sets the clock this way: `21=yy 22=MM 23=dd 24=hh 25=mm 26=ss`) | |
| `/view/hard/setLog` | GET | `csn register value` - one logger parameter | **tool** `logger set` |
| `/view/hard/setLogMult` | JSON | `csn values: [{"register": 17, "value": "host"}, {"register": 18, "value": "port"}]` | |

Logger parameter tags are the same as over Bluetooth (docs/PROTOCOL.md section 4), written in decimal.
The portal also uses 4 (data upload interval), 33 (stored history records), 72-74 and 88 (EMS / charging
settings of some loggers).

## Live push (MQTT)

The web portal receives live values over MQTT on a secure WebSocket:

| Item | Value |
| --- | --- |
| Broker | `wss://cloud.aohaidigitalpower.com:8080/mqtt` |
| Client id | any unique string (the portal uses `app_web_<n>`) |
| User / password | account name / MD5 of the password (as for the login) |
| Keep-alive | 50 s, clean session off |
| Topic | the logger serial (`csn`) |
| Payload | JSON with `deviceInfo` (same fields as `/view/data/deviceInfo`) |

**tool** `live` (needs `pip install 'aohai-ble-tool[mqtt]'`). *Experimental:* in December 2026 the broker
port did not accept connections from outside, so this has not been confirmed.

## Other portal areas (not used by the tool)

- Plants: `/view/station/list`, `info`, `data`, `energyStat`, `add`, `update`, `delete`, `addDevice`,
  `upload`, `listSite`
- Big-screen dashboard: `/view/screen/list`, `info`, `chart`, `deviceInfo`
- Time-of-use periods: `/view/period/info`, `/view/period/addOrUpdate`
- Energy management (HEMS, dynamic prices): `/view/hems/prices`, `openEms`, `tempList`, `tempInfo`,
  `delTemp`, `aiNorm`, `addAiNorm`, `aiEnable`, `aiProcess`
- EV chargers: `/view/charge/*`, `/view/chargeSet/*`
- Account: `/view/user/info`, `/view/user/update`
