# Minimal STM32F103ZE Bootloader

This Keil project checks the App vector table and installs a pending image
from W25Q64 before jumping to the App. The entry point in `Core/Src/main.c`
delegates boot flow to separate platform, update, and handoff modules.

## Memory map

| Region | Start | Size |
| --- | ---: | ---: |
| Bootloader | `0x08000000` | `0x00008000` (32 KiB) |
| App | `0x08008000` | `0x00078000` (480 KiB) |
| SRAM | `0x20000000` | `0x00010000` (64 KiB) |

The App region matches `OTA_Bpotloader/MDK-ARM/OTA_Bpotloader/OTA_Bpotloader.sct`.

## Startup and recovery

At startup the Bootloader initializes I2C1 (EEPROM) and SPI1 (W25Q64), then
reads the App OTA record from AT24C02 at address `0x50`. An update is installed
only when the record has the expected magic, version, valid record CRC, and
`PENDING` state. The record format matches the App OTA implementation.

For a pending update, the Bootloader checks the image length and CRC32 against
the BIN in W25Q64, and validates the staged MSP and reset vector. It erases the
App region, copies the image using halfword Flash programming, verifies the
copied CRC and App vectors, and only then rewrites the EEPROM record to
`EMPTY`. The EEPROM record remains `PENDING` throughout installation. If power
fails during erase or copy, the next reset repeats the full copy from the
unchanged W25Q64 staging image.

If no update is pending, the Bootloader checks the first two App words:
MSP must be 8-byte aligned and within SRAM, and the reset handler must be a
Thumb address inside the App region. It then stops SysTick, points VTOR at the
App vector table, loads the App MSP, and branches to the App reset handler.
If a pending image fails validation or installation, it stays in a WFI loop;
it does not clear the update flag or jump into a possibly partial App.

The implementation is split by responsibility:

- `main.c`: minimal program entry; calls `Bootloader_Run()`.
- `bootloader_platform.c`: HAL, clock, I2C1, and SPI1 initialization.
- `bootloader_update.c`: EEPROM record validation, W25Q64 CRC check, internal
  Flash erase/copy/readback, App vector validation, and success flag clearing.
- `bootloader.c`: chooses whether to install a pending image, validates App
  vectors, prepares CPU state, and performs the handoff.
- `bootloader.h`: public interface used by `main.c`.
- `bootloader_update.h`: update result and installer interface.

The update CRC check detects data corruption in the staged and copied images;
the vector check also rejects obviously invalid App entry points. Neither is
a cryptographic authenticity check.

## Build and program

Open `MDK-ARM/Bootloader.uvprojx` in Keil µVision and build the `Bootloader`
target. Program the generated Bootloader HEX at `0x08000000` with ST-Link.
Keep BOOT0 low so the MCU boots from internal Flash.

When programming, use sector erase or another method that erases only sectors
covered by the Bootloader HEX. Do not use full-chip erase if you need to keep
the App already programmed at `0x08008000`.

After reset, a valid App should start. The current App can show its OLED text
and, if its OTA-enabled build is installed, send its startup status over
USART1. An invalid App leaves the CPU in the Bootloader loop.
