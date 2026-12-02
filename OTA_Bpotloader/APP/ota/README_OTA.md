# OTA firmware workflow

## Wi-Fi setup

Edit `wifi_config.h` on the computer that builds the App and enter the 2.4 GHz
Wi-Fi SSID and password. They are not stored in EEPROM or included in a message
to the assistant. The App starts an ESP8266 TCP server on port `5000`; its IP is
printed on USART1 after it joins Wi-Fi. A PC on the same LAN connects to that
IP and port. The PC utility must use TCP for this path; the existing serial
utility still uses USART1.

The ESP8266 UART is USART3: MCU PB10 (TX) to module RX and MCU PB11 (RX) from
module TX. USART1 remains PA9 (TX) and PA10 (RX). Both receive paths use their
own circular DMA buffer and feed the same OTA parser.

## Transfer protocol

The sender transmits the 13-byte header `START` + 32-bit little-endian image
length + 32-bit little-endian CRC32. Wait for `READY` before sending the raw BIN
bytes. The App stages the image in W25Q64, verifies CRC32, then writes an
EEPROM V2 PENDING record with source `UART` or `WIFI` and resets. The Bootloader
accepts V2 only, verifies the staged image and vectors, installs it, verifies
internal Flash, then clears PENDING. An interrupted transfer leaves the App
intact; an interrupted installation leaves PENDING set so the Bootloader retries.

W25Q erase/write and image processing run in the foreground OTA loop. DMA only
copies received bytes to RAM; EEPROM and external Flash operations are not run
from an interrupt handler.
