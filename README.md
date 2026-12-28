# aohai-ble-tool

Command line tool for hybrid inverters built on the **Aohai** platform (sold as SANDISOLAR and other brands,
e.g. AO-6KSL-G3 / SD-PRO-EU 6.5K) that talks to the **stock Wi-Fi/BLE logger** over Bluetooth.
No cloud, no RS-485 wiring, no soldering. Works on Linux, macOS and Windows.

> [!TIP]
> Just want to see the inverter in **Home Assistant**? Use the companion integration
> [vetalkordyak/ha-sandisolar-ble](https://github.com/vetalkordyak/ha-sandisolar-ble) - it reads the same
> logger over Bluetooth (host adapter or ESPHome proxy), no extra hardware.

- read any input / holding register
- write settings (dry run unless `--yes`, value is read back after writing)
- show serial number and firmware versions
- list, download and verify official firmware files (downloaded on the fly from the vendor CDN;
  no firmware is stored in this repository)
- update the **logger** firmware: started over BLE, the logger downloads the file itself over Wi-Fi
  (from the vendor CDN, or from a temporary server on your computer for a file you picked)
- update the **inverter** firmware (ARM and DSP): the vendor way (the logger downloads the file and
  passes it to the inverter), or directly over Bluetooth from your computer, no Wi-Fi needed
  (the same sequence the HaiPower app's "Local upgrade" uses)
  - ARM and DSP updates over Bluetooth (`--direct`) confirmed on a real inverter, see below

> [!WARNING]
> **Security: the stock logger's Bluetooth has no protection.** Every logger uses the same built-in
> encryption key and there is no pairing or PIN. While the logger's Bluetooth is enabled, **anyone within
> radio range (typically 10-50 m) can read the inverter and change its settings - even switch it off or
> start a firmware update - without any password or account.** This is a flaw of the vendor's logger, not
> something this project adds; but this project works through it, and keeping Bluetooth enabled for it
> keeps the door open.
> Reduce the risk: enable Bluetooth only when you need it (the logger switches it off after ~30 minutes
> without traffic), and do not leave it on in places where strangers can get close (apartment blocks,
> street-side installations). The vendor was notified in December 2026.

> [!CAUTION]
> **USE ENTIRELY AT YOUR OWN RISK. THE AUTHOR ACCEPTS NO RESPONSIBILITY OR LIABILITY FOR ANY DAMAGE,
> LOSS OR CONSEQUENCES OF ANY KIND IF SOMETHING GOES WRONG.**
>
> This is an unofficial hobby project, not affiliated with, endorsed or supported by Aohai or SANDISOLAR.
> Changing settings or updating firmware can permanently damage ("brick") the inverter, cut power to your
> loads, harm your battery, void the warranty and, on grid-connected systems, break grid-code compliance
> or certification. You alone are responsible for what you do with this tool and for checking that it is
> legal and safe in your situation. The software is provided "as is", without warranty of any kind
> (see [LICENSE](LICENSE)). If you are not sure what a command does, do not run it.
>
> The tool only accepts official, CRC-verified firmware files.

## Install

Python 3.10+.

```bash
pip install git+https://github.com/vetalkordyak/aohai-ble-tool
```

Bluetooth must be enabled on the logger first: HaiPower app > Setting > General Setting >
Bluetooth Enabled > Enable > **Set**. Repeat this if the logger stops advertising.

## Usage

```bash
aohai scan                         # find loggers nearby
aohai info                         # serial and firmware versions (the only logger in range)
aohai -d WF12345678 read input 0 40
aohai read holding 0 70

aohai regs                         # writable settings: name, cloud key, scale, firmware limits
aohai get                          # current value of every safe setting, in physical units
aohai get acChargingCurrent offLineLoadFirstStopSoc
aohai set offLineLoadFirstStopSoc 20   # dry run: checked against the firmware limits (5..90 %)
aohai set offLineLoadFirstStopSoc 20 --yes   # write, then read back
aohai set acChargingCurrent 50 --force --yes # 50 A -> raw 500; no known limits for this one, so --force
aohai write 201 38 --yes           # low-level raw write (same safety checks)

aohai set screen_language 0 --yes  # screen language: 0 = English, 1 = Turkish
aohai backup                       # save all settings to backup-<date>.json
aohai action reset-stats --yes     # clear energy counters
aohai action battery-wake --yes    # wake a sleeping battery (BMS)
aohai action factory-reset --yes   # factory settings: asks you to type a confirmation, backs up first

aohai logger get                   # logger version, serial, server, time, Wi-Fi SSID
aohai logger params                # known logger parameter tags
aohai logger set reboot 1 --yes    # restart the logger

aohai fw list                      # known official firmware links
aohai fw list --cloud              # + links the HaiPower cloud offers for your devices
aohai fw download ADBA04           # into ./firmware (or $AOHAI_FIRMWARE_DIR)
aohai fw info firmware/*.*         # header, length and CRC32 check, firmware type
aohai fw pack my_image.bin out.bin # add the upgrade header to an image you built

aohai flash AA05_1012              # logger update: dry run, shows the command it would send
aohai flash AA05_1012 --yes        # the logger downloads the official file from the vendor CDN
aohai flash ./my_logger.bin --unofficial --yes   # served from this computer; asks to type FLASH LOGGER

aohai flash ADBA04                 # inverter ARM update: dry run, shows versions, method and plan
aohai flash ADBA04 --yes           # the logger downloads the file and sends it to the inverter
aohai flash ADBA03 --direct --yes  # send the file block by block over Bluetooth, with progress
aohai flash DAAA17 --yes           # DSP (power stage): official files only (via the logger, or --direct)
```

An inverter update shows the logger name and asks you to type `FLASH ARM` / `FLASH DSP` before it starts.
The file's version family (the four letters, e.g. `ADBA`) must match the firmware the inverter runs,
otherwise the update is refused (`--force` overrides); a downgrade only gives a warning. The inverter
installs nothing unless the whole file arrived and its CRC32 matches, so an interrupted transfer leaves the
running firmware untouched; the logger then stays in update mode (no data for the cloud / Home Assistant)
until it reboots itself within an hour, or at once with `aohai logger set reboot 1 --yes`. At the end the
inverter restarts by itself: the "accepted" status is visible only for a moment, so if the tool misses it,
it says so, tells you not to power the inverter off and compares the firmware versions afterwards. It
reports success only when the inverter shows the version of the file. Both updates have been done with
`--direct` on a real AO-6KSL-G3: DSP DAAA17 -> DAAA18 (about 5 minutes for the transfer, 1.5 minutes for
programming the DSP) and then ARM ADBA04 -> ADBA06 (about 20 minutes for the transfer, 1 minute for the
restart), with the progress shown. Make a `backup` first and compare it afterwards: a new firmware can add
settings or change defaults. The logger-download path is less tested: keep the official files at hand.

Every `flash` first checks the file: header, length, CRC32, firmware type and target, and whether it is a
known official release (SHA-256). Unofficial files need `--unofficial` (and, for the logger, typing
`FLASH LOGGER`); unofficial DSP (power stage) firmware is always refused. For a logger update the logger
must reach your computer over Wi-Fi when the file is served locally; the temporary server listens only on
this computer's address in the logger's network. Downloads are checked against the catalog (size, SHA-256)
before they are stored.

If more than one logger is in range, choose one with `-d NAME`.

Safety checks: values outside the inverter's own write limits are refused; registers marked dangerous
(battery type, BMS mode, grid protection, ...) and registers whose limits are not known need `--force`;
service commands are only available as named `aohai action`s (erasing calibration or the grid code is
never sent), and the firmware update target register is reserved for `aohai flash`. Writes are skipped
when the value is already set (saves inverter EEPROM) and every write is read back.
`aohai logger set` needs `--force` for parameters that change the logger's serial, server or Wi-Fi or
wipe its data, and never sends the update parameter (`0x50`, reserved for `aohai flash`).

## Cloud

The same settings and readings are also available through the vendor's HaiPower cloud with your account
(useful away from home). Writes get the same safety checks as over Bluetooth. Login and password come
from `$AOHAI_USER` / `$AOHAI_PASSWORD` or a prompt and are never stored.

```sh
aohai cloud devices                # inverters and loggers in the account
aohai cloud status                 # power, SOC, energy counters
aohai cloud params                 # all settings as the portal shows them
aohai cloud history 2026-12-01     # one day of records
aohai cloud read 0 10              # registers, live through the logger
aohai cloud set offLineLoadFirstStopSoc 20 --yes
aohai cloud logger get version
aohai cloud live                   # pushed live data (MQTT, experimental; pip install 'aohai-ble-tool[mqtt]')
```

The API is described in [docs/CLOUD_API.md](docs/CLOUD_API.md).

## What is inside the inverter

The inverter is not one computer but three, each with its own firmware:

```
 phone app / cloud / this tool
            │  Wi-Fi, Bluetooth
   ┌────────▼────────┐
   │     LOGGER      │  small Wi-Fi + Bluetooth module (ESP32-C3), plugged into the inverter
   └────────┬────────┘
            │  serial cable (Modbus)
   ┌────────▼────────┐
   │       ARM       │  the "brain": touch screen, menus, settings, battery (BMS) communication,
   └────────┬────────┘  clock, statistics, talks to the logger (STM32 microcontroller)
            │  internal link
   ┌────────▼────────┐
   │       DSP       │  the "muscle": controls the power electronics - inverter, charger, MPPT,
   └─────────────────┘  grid relays, protections, fans (Texas Instruments C2000 chip)
```

| Part | File | What an update changes | Risk if it goes wrong |
| --- | --- | --- | --- |
| **Logger** | `AA05_1012.bin` | Wi-Fi, Bluetooth, cloud connection | low: it keeps the old firmware if the update fails; the inverter keeps running |
| **ARM** | `UPG_ARM_ADBA04.bin` | screen, menus, languages, settings, BMS protocols | medium: screen/settings may stop working until reflashed |
| **DSP** | `UPG_DSP_DAAA17.hex` | how power is converted, protections, grid behaviour | high: the inverter may stop producing power; only official files are accepted |

The version names you see in the app and on the screen map to these files: e.g. `ADBA04` is the ARM
firmware, `DAAA17` (shown as `DAAA1700`) the DSP firmware, `V1.0.1.2` (`AA05_1012`) the logger.

### Components

Hardware of the AO-6KSL-G3 (ARM `ADBA04`, logger `AA05_1012`). Items marked *(likely)* are not confirmed.

**ARM board (system controller + display)**

| Component | Details |
| --- | --- |
| Microcontroller | STM32F429/F439 class (Cortex-M4F, 180 MHz class, 2 MB flash), 91 interrupt vectors |
| Bootloader | first 16 KB of internal flash (`0x08000000`-`0x08003FFF`), not part of the upgrade file; the application starts at `0x08004000` |
| Display | 800 × 480 colour TFT, RGB565, driven by the chip's LTDC controller with DMA2D (Chrom-ART) acceleration; uses the ALIENTEK RGB-LCD driver; panel ID `0x4384` is the 4.3-inch 800 × 480 entry of that driver family *(actual glass size not confirmed)* |
| Display memory | external SDRAM (frame buffer at `0xD0000000`, 32 MB window) |
| Touch screen | capacitive, FocalTech FT5206 / FT5x06 family controller at I²C address `0x38`, on a bit-banged I²C bus (PH4 = SCL, PH5 = SDA) |
| GUI | LVGL v8 graphics library; 5 built-in fonts; languages English and Turkish |
| Operating system | FreeRTOS (14 tasks: `LcdDisplay`, `MasterDspSend` / `MasterDspReceive`, `WifiComm`, `External485Comm`, `Battery485Comm`, `BatteryCanComm`, `UsbCommunication`, `McuUpdate`, `EepromReadWrite`, `ExternalFlashReadWrite`, `UserFunction`, `Quick`, `IdleSystem`) |
| Settings memory | I²C EEPROM at address `0xA0` (24Cxx type, 2-byte addressing) - settings and counters live here |
| External flash | Winbond W25Q-series SPI NOR flash on SPI2 (CS = PB12) - firmware files are stored here before they are installed |
| DSP link | USART2, 38400 baud (100-byte frames with CRC) |
| Other serial ports | USART3 38400, UART4 9600, UART7 115200 - used for the logger, the RS-485 ports (external Modbus and BMS) and parallel operation *(exact mapping not yet confirmed)* |
| Battery communication | CAN1 (BMS CAN, e.g. Pylontech protocol) and RS-485 (BMS 485) |
| USB | USB OTG controller (task `UsbCommunication`; *likely* USB-stick firmware update / service port) |
| Real-time clock | internal RTC with 32.768 kHz crystal (LSE) |
| Measurements | ADC1 |

**Logger (Wi-Fi + Bluetooth module)**

| Component | Details |
| --- | --- |
| Chip | Espressif ESP32-C3 (RISC-V), ESP-IDF 5.5 |
| Bluetooth | Bluetooth LE, Bluedroid stack; GATT service `0x00FF`, characteristics `0xFF01` (data), `0xFF02`, `0xFF03`; manufacturer ID `0x3A61` in adverts |
| Wi-Fi | 2.4 GHz station; connects to the HaiPower cloud (`*.aohaidigitalpower.com`, TCP port 1886) |
| Firmware update | two OTA partitions; it switches to the new one only after the image is verified (otherwise it stays on the old firmware); HTTP/HTTPS downloader with resume (Range requests) |
| Storage | parameter table (100 slots, two copies with CRC), `user_data` partition (download buffer, resume record) |
| Link to inverter | UART, Modbus RTU (it polls the inverter for the cloud and passes BLE requests through) |

**DSP board (power stage)**

| Component | Details |
| --- | --- |
| Chip | Texas Instruments C2000 (TMS320C28x family) real-time controller *(likely)* |
| Controls | DC/DC (battery), LLC, inverter bridge, PV MPPT, grid / generator relays, protections, fans *(fan control is in the DSP, not the ARM)* |

How an update travels: the logger receives the file (it downloads it over Wi-Fi, or this tool sends it
over Bluetooth), passes ARM/DSP files to the ARM over the serial link, the ARM stores the file in its
external flash chip, checks it and then installs it - itself (ARM) or into the DSP.

## Firmware files

All three share a 20-byte header: `u32 0`, `u32 length`, `u32 CRC32(payload)`, 8 zero bytes (big-endian).
There is no digital signature: the CRC only protects against corrupted downloads, not against modified files.
`.bin` files are raw binary images; the DSP file is Intel HEX text.

## Protocol

See [docs/PROTOCOL.md](docs/PROTOCOL.md). It also covers the logger's cloud connection (MQTT over TLS) and its serial console; the logger
has no local network service, so on the local network it can only be reached by Bluetooth or by wire. In short: GATT service `0x00FF`, characteristic `0xFF01`
(write + notify); frames carry AES-128-CBC encrypted payloads; function `0x17` passes raw Modbus RTU
to the inverter.

Prior work: [PiotrAuguscik/sandisolar-esp32](https://github.com/PiotrAuguscik/sandisolar-esp32)
(BLE read protocol), [vetalkordyak/ha-sandisolar-ble](https://github.com/vetalkordyak/ha-sandisolar-ble)
(Home Assistant integration, same author).

## License

MIT
