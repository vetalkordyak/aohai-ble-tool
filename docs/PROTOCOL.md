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

Bluetooth is switched on by inverter holding register **231** (`1` = enable). The logger resets the
low byte after it has started, so "enable" has to be written again after a reboot. It switches itself
off after ~30 min without traffic.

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
| 7 result | read holding **67** | `0` while checking (~6 s), `100` = accepted, `200` or more = error |

All values big-endian. N and CRC32 are the header fields: the 20-byte header itself is not sent, the rest
of the file is sent as is (for a file that carries the header twice, the inner header is part of the data).
Block i is stored at offset i x 1024 of the ARM's external flash. After `100` the ARM restarts and installs
the image itself (an ARM file) or programs the DSP (a DSP file). Nothing is installed unless the whole file
arrived with a matching CRC32. The ARM rejects the sequence while it reports an initialisation fault.

Sending a block again is harmless. Holding 67 reads `90` when no update is running. After `end` it reads
`0` for about 6 seconds, then `100` only for a moment before the ARM resets itself, so a reader can miss
`100`: no answer (or `90` again) after `0` means the ARM is most likely restarting to install the file -
do not power the inverter off, compare the firmware versions afterwards. The final value for a DSP update
has not been confirmed.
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
| 66 / 67 | firmware update target (`0x0001` ARM, `0x0010` DSP) / status (`100` OK, `>= 200` error) |
| 134 | `165` = wake the battery (BMS) |
| 201 | flags: bit 0 = ECO (energy saving), others: auto restart after overload / over-temperature, ... |
| 231 | logger Bluetooth enable |
| 3000-3016 | time-of-use periods *(unconfirmed)* |
| 5000-5008 | remote EMS control *(unconfirmed)* |
