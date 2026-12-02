# STM32 + ESP8266 配套 OTA 升级上位机

本目录为配套的 PC 端 OTA 升级工具，与 `OTA_Bpotloader`（App 接收端）及 `bootloader_code`（Bootloader 搬运端）完全匹配，同时支持 **ESP8266 Wi-Fi（TCP 5000）** 与 **USART1 串口（115200 8N1）** 双模升级，提供 **Web 图形界面** 与 **命令行模式**。

## 目录内容

- `start_ota_gui.bat`：Windows 双击一键启动 Web 图形界面
- `ota_sender.py`：上位机主程序（Web 服务 + 局域网扫描 + 串口抓 IP + 固件向量表预校验 + CLI）
- `requirements.txt`：可选串口依赖（`pyserial`，仅串口升级/抓 IP 时需要；Wi-Fi 模式零依赖）

## 1. 快速启动（Web 图形界面）

1. **Wi-Fi 模式**：安装 Python 3 即可，无需额外依赖。
2. **串口模式 / 串口抓 IP**（可选）：
   ```powershell
   py -m pip install -r requirements.txt
   ```
3. 直接双击 `start_ota_gui.bat`，或在终端执行：
   ```powershell
   py ota_sender.py
   ```
   程序会自动在浏览器打开本地操作界面。

## 2. 界面操作步骤

1. **定位开发板**：
   - **Wi-Fi 模式**：确保电脑与 ESP8266 在同一 2.4 GHz 局域网，点击 **“局域网扫描设备”** 自动发现开放 `5000` 端口的 ESP8266，或手动输入 IP 后点击 **“测试连接”**；也可在接了 `USART1` 时点击 **“从串口捕获 IP”** 并按开发板复位键自动读取。
   - **串口模式**：切换到 **“USART1 串口升级”** 标签页并选择对应的 USB-TTL 端口。
2. **选择 App `.bin` 固件**：
   - 拖入或选择编译生成的 App `.bin`（默认输出在 `../OTA_Bpotloader/bin/OTA_Bpotloader.bin` 或 `../OTA_Bpotloader/MDK-ARM/OTA_Bpotloader/OTA_Bpotloader.bin`）。
   - 上位机会自动校验长度（≤ 480 KB）、计算 IEEE CRC32，并核对 `MSP`（`0x20000008..0x20010000` 且 8 字节对齐）与 `Reset_Handler`（`0x08008000..0x0807FFFF` Thumb 地址），避免误传 `0x08000000` 固件。
3. **开始升级**：
   - Wi-Fi 建议保持默认 **“稳定推荐 (~8.8 KB/s, 512B/包)”** 档位，匹配 `USART3` 115200 波特率与 1024B DMA 缓冲。
   - 点击开始后依次完成 `连接 → START → 擦除 W25Q64 → 传输 BIN → CRC32 校验与复位`。收到 `DONE` 后设备自动重启，Bootloader 会将新固件刷入内部 Flash 并启动。

## 3. 命令行模式（CLI）

```powershell
# 扫描局域网内开放 TCP 5000 的 ESP8266
py ota_sender.py --scan

# 通过 Wi-Fi 无线升级
py ota_sender.py --wifi 192.168.1.105:5000 ..\OTA_Bpotloader\bin\OTA_Bpotloader.bin

# 通过 USART1 串口升级
py ota_sender.py --serial COM5 ..\OTA_Bpotloader\bin\OTA_Bpotloader.bin
```

> 若使用根目录的 `flash.py`，还可实现“一键编译 + 自动走 Wi-Fi / 调试器烧录”（例如 `py flash.py -b --wifi auto`）。
