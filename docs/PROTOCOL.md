# Protocol

Applies to the stock Wi-Fi/BLE logger (ESP32-C3, firmware `AA05_1012` / V1.0.1.2) on Aohai-platform
inverters (tested model: AO-6KSL-G3 with ARM `ADBA04`, DSP `DAAA17`). Items marked *(unconfirmed)* have
not been checked on a real device yet.

## 1. Bluetooth

| Item | Value |
| --- | --- |
| Advertised name | logger serial, e.g. `WF12345678` |
| Manufacturer ID | `0x3A61` (14945) or `0x3A41` |
| Service | `0x00FF` |
| Characteristics | `0xFF01` write + notify (all traffic), `0xFF02` read, `0xFF03` write |
| Replies | notifications on `0xFF01`, split into MTU-3 chunks; reassemble by the length field |
| Max frame | 0x600 bytes |

Bluetooth is controlled by inverter holding register **231**. Observed on logger firmware `AA05_1012`
(December 2026, written through the cloud):

- the register reads `0x0001` while Bluetooth is on and `0x0000` after it was switched off;
- writing `0` switches Bluetooth off within about a minute;
- writing `1` after `0` switches it back on; the logger advertises again within about a minute.

The logger reacts to the change from 0 to 1, as the app's *Bluetooth Enabled → Set* does. Bluetooth also
stops after ~30 min without traffic and after a logger restart, and the register may still read `1` then
*(unconfirmed)*: to switch it back on, write `0`, wait a few seconds, then write `1`.

## 2. Frame

```
offset size
0      2   L      = 8 + len(ciphertext)          (big-endian)
2      1   0x00
3      1   0x01
4      2   L2     = len(ciphertext) + 2
6      1   corr   correlation id, echoed in the reply
7      1   func   0x17 / 0x18 / 0x19
8      n   AES-128-CBC(plaintext), key "aohai03_aes16key", IV "aohai03_aes16Ivs",
           zero padding, at least 32 bytes
8+n    2   CRC16/Modbus over bytes 0..8+n-1, big-endian
```

Plaintext always starts with the logger name (10 bytes, as advertised), followed by the function body.

## 3. Functions

### 0x17 - Modbus passthrough

Body: `u16 len` (BE) + raw Modbus RTU frame (slave, PDU, CRC little-endian). The reply has the same
layout. The logger does not filter function codes: `0x03`, `0x04`, `0x06` and `0x10` all pass.

Note: a single `0x06` write to a register whose low address byte is `0x42` (66, 322, ...) or any RTU
frame with function `0x17` puts the logger into firmware-update mode: it stops polling the inverter for
the cloud and restarts after one hour.

### 0x18 - set logger parameters

Body: `u16 K` (BE), `u16 0`, then K times `u16 tag`, `u16 len`, `value` (usually ASCII).
All TLVs must fit in the first 256 bytes of the frame. Reply: `u16 last tag`, `u8 0` - the status is
always 0, read the value back with 0x19.

### 0x19 - get logger parameters

Body: `u16 K` (BE), then K times `u16 tag`. Reply: `u16 K`, `u8 0`, then K times `u16 tag`, `u16 len`,
`value`. Tag `0x1F` returns the logger's current time; tag `0x4B` starts a Wi-Fi scan.

## 4. Logger parameters

| Tag | Name | Notes |
| --- | --- | --- |
| 0x08 | serial | logger serial, also the BLE name - do not change |
| 0x0C / 0x1D | DNS 1 / 2 | |
| 0x0E | IP | current IP address |
| 0x10 | MAC | |
| 0x11 / 0x12 | server / port | cloud server, default `cloud.aohaidigitalpower.com:1886`; checked before it is saved |
| 0x13 | backup server | |
| 0x15 | version | logger firmware version, e.g. `V1.0.1.2` |
| 0x16 | hardware version | |
| 0x19 / 0x1A | netmask / gateway | |
| 0x1E | time zone | |
| 0x1F | time | `YYYY-MM-DD hh:mm:ss` |
| 0x20 | reboot | `1` restarts the logger after ~5 s |
| 0x21 | clear archive | any value clears the stored history |
| 0x23 | factory reset | `1` resets the logger (keeps serial, server and Wi-Fi) and restarts it |
| 0x2C | inverter firmware type | type of the last inverter update (`2` / `3` / `4`) |
| 0x38 / 0x39 | Wi-Fi SSID / password | the logger reconnects immediately |
| 0x3D | SDK version | |
| 0x4E / 0x4F | regional server / port | e.g. `eu.aohaidigitalpower.com:1886` |
| 0x50 | upgrade | starts a firmware update, see below |

## 5. Firmware update

### File format

20-byte header (big-endian): `u32 0`, `u32 payload length`, `u32 CRC32(payload)`, 8 zero bytes, then the
payload. No signature.

| Kind | Payload |
| --- | --- |
| logger | ESP32-C3 application image (`0xE9` magic, model code `"05"` at payload offset 0x120) |
| ARM | STM32 image for `0x08000000` (first 16 KB = `0xFF`, application vector table at `0x08004000`) |
| DSP | Intel HEX text |

### Starting an update (tag 0x50)

Value: `c#type0K#URL`

| K | Target | c |
| --- | --- | --- |
| 1 | logger | `1` (with `2`/`3` the file is only stored, not installed) |
| 2 | DSP (`.hex`) | `2` |
| 3 | ARM (`.bin`) | `2` |
| 4 | download only | |

The logger downloads the URL itself over Wi-Fi (HTTP or HTTPS, URL up to ~190 characters). It always
uses Range requests (`bytes=0-19` for the header, then `bytes=20-`), so the server must support Range;
downloads resume after an interruption. Progress is only reported to the cloud, not over Bluetooth.

The logger installs its own update only if the CRC, the ESP image and the model code are valid; it
otherwise keeps running the old firmware. It restarts ~10 s after a successful update.

### Inverter (ARM / DSP)

The logger passes ARM and DSP files to the inverter's ARM controller over its serial link using Modbus
RTU (slave 1) and a vendor function code `0x17`. The same frames can be sent from a computer through the
BLE passthrough (function `0x17` of the logger, section 3), which is what `aohai flash --direct` does.

| Step | Request | Reply |
| --- | --- | --- |
| 1 select target | `06` write holding **66** = `0x0001` (ARM `.bin`) or `0x0010` (DSP `.hex`) | echo |
| 2 size | `17 02 00 04` + u32 N | `17 02 00 02 00 00` |
| 3 checksum | `17 03 00 04` + u32 CRC32 | `17 03 00 02 00 00` |
| 4 erase | `17 04 00 02 00 00` | exception `97 01` or no answer while busy (repeat), then `17 04 00 02 00 00` |
| 5 block i | `17 05` + u16 (2 + len) + u16 i + up to 1024 bytes | `17 05 00 02` + u16 i; exception `97 01`: send the block again |
| 6 end | `17 06 00 02 00 00` (send it once) | `17 06 00 02 00 00` |
| 7 result | read holding **67** | `0` while checking, DSP only: `1`..`99` % while programming the DSP, `100` = done, `201`..`211` = error |

All values big-endian. N and CRC32 are the header fields: the 20-byte header itself is not sent, the rest
of the file is sent as is (for a file that carries the header twice, the inner header is part of the data).
Block i is stored at offset i x 1024 of the ARM's external flash. For an ARM file the ARM restarts after `100`
and installs the image itself; for a DSP file it programs the DSP first (progress in holding 67) and
shows `100` when done. Nothing is installed unless the whole file
arrived with a matching CRC32. The ARM rejects the sequence while it reports an initialisation fault.

Sending a block again is harmless. Holding 67 reads `90` when no update is running. After `end` it reads
`0` for about 6 seconds, then `100` only for a moment before the ARM resets itself, so a reader can miss
`100`: no answer (or `90` again) after `0` means the ARM is most likely restarting to install the file -
do not power the inverter off, compare the firmware versions afterwards.

A DSP update (observed, 341 blocks): `0` for a few seconds, then `8`, `19`, `31` ... `99` and `100` after
about 95 s; the inverter then reports the new DSP version. During this `90` is progress, not "idle".

Error codes in holding 67 (names as the HaiPower app shows them):

| Code | Meaning |
| --- | --- |
| 201 | file CRC error |
| 202 | wrong file type / model |
| 203 | could not stop normal communication |
| 204 | bad file information |
| 205 | update handshake failed |
| 206 | erasing the chip failed |
| 207 | sending the start address failed |
| 208 | sending the update file failed |
| 209 | sending the file CRC failed |
| 210 | sending the update completion failed |
| 211 | update timeout |

The HaiPower app's "Local upgrade" sends this same sequence over Bluetooth (DSP `.hex` files first, then
ARM) and polls holding 67 the same way.
Writing register 66 also switches the logger into update mode for up to an hour (section 3).

## 6. Inverter registers

`aohai_tool/registers.json` lists the holding and input registers with names, scale, unit, the
firmware's write limits, the matching HaiPower cloud key and a safety class (`safe`, `caution`,
`dangerous`, `ro`). Values outside the write limits are rejected by the inverter.

Notable holding registers:

| Reg | Meaning |
| --- | --- |
| 0 | inverter on/off (`0` = standby) |
| 21-26 | clock: year (2 digits), month, day, hour, minute, second |
| 47 | screen language: 0 = English, 1 = Turkish |
| 65 | service commands: `0x01` clear statistics, `0xA0` factory settings (others erase calibration / grid code) |
| 66 / 67 | firmware update target (`0x0001` ARM, `0x0010` DSP) / status (`90` idle, `0`..`99` progress, `100` OK, `201`..`211` error) |
| 96 | CT check / calibration: `1` calibrate, `2` check, `255` reset (also clears 540) |
| 99 | inverter function: `0` open, `1` close (not kept after a restart) |
| 117 | forced EPS (off-grid output forced on): `0` / `1`; takes effect only with DSP DAAA18 or later (DAAA17 ignores it) |
| 132 | battery-related value, 48.00..59.20 V (0.01 V) accepted, but the firmware does not use it; reset at start-up to its default when out of range (default 400 with ADBA04, 300 with ADBA06, which is why it changes after the update) |
| 134 | `165` = wake the battery (BMS) |
| 201 | flags: bit 0 = ECO (energy saving), others: auto restart after overload / over-temperature, ... |
| 227 / 228 | Smart Load recovery voltage (0.1 V) / SOC (%), new in ADBA06 (defaults 48.0 V / 60 %) |
| 231 | logger Bluetooth: `1` = on, `0` = off (see section 1) |
| 536 | `1` = clear the active fault (one-shot); DSP faults are cleared only with DAAA18 or later |
| 540 | CT calibration result, reported by the DSP |
| 3000-3016 | time-of-use periods *(unconfirmed)* |
| 5000-5008 | remote EMS control *(unconfirmed)* |
| 6003-6032 | two factory identifier strings (ADBA06 widened them; they may read as `0xFFFF` after the update) |

ADBA06 also accepts writes to 112 (a 0/1 flag passed to the DSP, which neither DAAA17 nor DAAA18 uses: no effect), 6034 and 6037 (unknown)
and 10022-10026 (DSP test words: do not write). 114 and 10002-10005 are no longer writable.

### Cooling fans

The fans are run by the DSP (power stage), not by the ARM. Nothing about them can be set over Modbus:
there is no register for a fan mode, curve or threshold. Input register 106 (`fan_speed`) is never filled
and always reads 0. The heatsink temperatures are input registers 10 (inverter), 11 (boost IPM) and
12 (LLC), in 0.1 °C.

Behaviour of the official DSP firmware DAAA17 / DAAA18 (times are approximate):

| Hottest heatsink | Fan speed |
| --- | --- |
| below 25 °C | off |
| 25-35 °C | 30 % for about 1 minute, then off for about 5 minutes, repeating |
| 35-60 °C | 30 % at 35 °C rising linearly to 100 % at 60 °C (+2.8 % per °C) |
| above 60 °C | 100 % |

- The fans may run while the inverter is working, and always above 50 °C (until it is below 40 °C) or
  while a fan fault is active. This is why they can spin at zero load: an idle inverter still warms its
  heatsinks.
- New in DAAA18: a load above 50 % of the rated power for about 5 minutes keeps the fans at 30 % or more
  at any temperature, until the load stays below 40 % for about 5 minutes. With DAAA17 the fans stayed off
  below 25 °C whatever the load.
- The two fans start about 5 seconds apart.
- A fan failure is reported by an alarm line from each fan (there is no speed sensor), checked only above
  50 % speed. An alarm held for about 25 seconds raises the fan fault ("Fan Abnormal" on the screen and in
  the app); about 5 seconds without it clears the fault.

## 7. Local network access

The logger offers **no local network service**: no web page, no access-point mode, no Modbus TCP, no UDP
discovery, no mDNS, no open ports. It only makes outgoing connections: to the cloud (below), to a
download URL during a firmware update, and the usual DHCP/DNS. Locally it can be reached only over
Bluetooth (sections 1-4) or by wire (section 9). The firmware contains Espressif SmartConfig code for
Wi-Fi provisioning, but no way to start it was found *(unconfirmed)*.

## 8. Cloud connection

| Item | Value |
| --- | --- |
| Transport | MQTT 3.1.1 over TLS |
| Server | logger parameters `0x11` / `0x12` (default `cloud.aohaidigitalpower.com:1886`); a second connection to `0x4E` / `0x4F` when parameter `0x4D` is `1` |
| TLS | server certificate **not verified**, SNI = host name, no client certificate |
| MQTT login | client id = user name = logger serial, plus a fixed password; keep-alive 420 s, clean session off |
| Topics | logger publishes to `<serial>` (QoS 1), subscribes to `S/<serial>` |
| Keep-alive | PINGREQ every 50 s; reconnects after 70 s without a ping response |

Start-up: CONNECT, SUBSCRIBE, PINGREQ. The logger starts sending data only after the first ping response.
It first sends a parameter report (function `0x19`), then the register uploads.

Each MQTT message carries one frame in the Bluetooth format (section 2), with two differences: byte 3 is
`0x07` instead of `0x01`, and the plaintext starts with the logger serial (10 bytes) followed by 20 bytes
(functions 05, 06, 10, 16, 17, 18, 19: zeros) or by the inverter serial (30 bytes) plus 20 zeros (other
functions). Byte 6 is `1`.

| Function | Direction | Meaning |
| --- | --- | --- |
| `0x19` | logger → server | logger parameter report (sent after every connect); server → logger: request a report of given tags |
| `0x03` | logger → server | holding registers, all blocks, every 2 hours |
| `0x04` | logger → server | input registers, every few minutes aligned to 5-minute boundaries (interval probably from parameter `0x04`) *(unconfirmed)* |
| `0x05` | server → logger | read registers `start..end` (FC 3 or 4); answered with the data |
| `0x06` / `0x10` | server → logger | write one / several registers |
| `0x17` | server → logger | raw Modbus RTU passthrough, as over Bluetooth |
| `0x18` | server → logger | set logger parameters, as over Bluetooth (tag `0x50` starts a firmware update) |
| `0x25` | logger → server | firmware update progress |

Registers polled from the inverter (slave 1, every 5 s), chosen by the protocol code in holding register
2: holding 0-374 (plus 3000-3124 for codes 1010-1999 and 2010-2999) and input 0-499; codes 10000+ use
only holding 0-124 and input 0-124.

**Local replacement server.** The server certificate is not checked, so a local MQTT broker with any TLS
certificate that accepts the logger's login can take the cloud's place. It can be reached by
pointing parameters `0x11` / `0x12` at it, or by local DNS for the cloud host name. The broker must answer
CONNECT, SUBSCRIBE and PINGREQ. The logger appears to keep a new server address only after it has
connected to it successfully *(unconfirmed)*. Not yet tried on a real logger.

## 9. Serial console

The serial line that links the logger to the inverter (115200 8N1) also accepts plain-text commands, with
no password. Tag numbers are decimal:

```
USB_CMD_SET:<tag>,<value>   ->  USB_ACK_SET:<tag>,<value>     set a logger parameter (tag < 100)
USB_CMD_GET:<tag>           ->  USB_ACK_GET:<tag>,<value>     read a logger parameter (1..99)
```

`USB_CMD_SET:32,1` restarts the logger and `USB_CMD_SET:35,1` resets it to factory settings. A second
UART accepts the same commands as `UART_CMD_SET` / `UART_CMD_GET`, without replies. *(Unconfirmed on a
real device.)*
