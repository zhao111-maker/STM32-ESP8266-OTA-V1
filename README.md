# STM32F103ZE + ESP8266 无线 / 串口双模 OTA 升级系统

这是一个基于 **STM32F103ZET6** 的嵌入式远程固件升级（OTA）工程，包含 **Bootloader 引导程序**、**App 主程序** 以及 **PC 配套升级上位机**。

设备在正常运行时可通过 **ESP8266 Wi-Fi（局域网 TCP）** 或 **USART1 串口** 接收新固件并暂存到外部 Flash（W25Q64），校验通过后写入 EEPROM（AT24C02）升级标志并自动复位；重启后由 Bootloader 将新固件安全搬运至内部 Flash 并跳转启动，全程具备 **CRC32 校验、向量表合法性检查与掉电重试保护**。

---

## 一、硬件条件与接线

本工程基于 **STM32F103ZET6**（Cortex-M3，512 KB Flash / 64 KB SRAM，8 MHz 外部晶振倍频至 72 MHz，适配野火霸道 / 指南者 F103 类开发板）。

| 模块 | 型号 / 参数 | MCU 接口与引脚 | 作用 |
| :--- | :--- | :--- | :--- |
| **主控 MCU** | STM32F103ZET6 | SWD（首次烧录用） | 运行 Bootloader 与 App |
| **外部 Flash** | W25Q64（8 MB） | `SPI1`：`PA4`(CS)、`PA5`(SCK)、`PA6`(MISO)、`PA7`(MOSI) | 暂存接收到的新 App `.bin` 固件 |
| **EEPROM** | AT24C02（256 B，7位地址 `0x50`） | `I2C1`：`PB6`(SCL)、`PB7`(SDA)，100 kHz | 保存 OTA 事务状态、固件长度与 CRC32 |
| **OLED 屏** | 0.96" SSD1306（128×64，7位地址 `0x3C`） | 共用 `I2C1`：`PB6`(SCL)、`PB7`(SDA) | 显示当前 App 版本与运行状态 |
| **Wi-Fi 模块** | ESP8266（AT 固件，如 1MB DOUT v1.5.4.1） | `USART3`：`PB10`(TX→RX)、`PB11`(RX←TX)，115200 8N1；`PG13`(CH_PD)、`PG14`(RST) | STA 模式连入 2.4G Wi-Fi，开启 TCP Server `5000` 端口 |
| **调试/串口 OTA** | USB-TTL（CH340 等） | `USART1`：`PA9`(TX)、`PA10`(RX)，115200 8N1 | 输出启动日志/IP，同时支持有线串口 OTA |

### 存储空间分区

| 存储介质 | 地址范围 | 大小 | 用途 |
| :--- | :--- | :--- | :--- |
| **内部 Flash** | `0x08000000 ~ 0x08007FFF` | 32 KB | Bootloader 程序区 |
| **内部 Flash** | `0x08008000 ~ 0x0807FFFF` | 480 KB | App 程序区（`VTOR` 偏移 `0x8000`） |
| **W25Q64** | `0x000000` 起（最大 480 KB） | 8 MB | 新 App 固件暂存区 |
| **AT24C02** | `0x00 ~ 0x13` | 20 B | OTA V2 升级记录（含状态位与双 CRC32） |

---

## 二、代码架构

### 目录结构

```text
bootloader_project/
├── bootloader_code/          # Bootloader Keil 工程 (起始地址 0x08000000)
│   ├── Core/Src/
│   │   ├── main.c                  # 入口，直接调用 Bootloader_Run()
│   │   ├── bootloader.c            # 启动策略：决定是否更新、校验向量表、切换 VTOR/MSP 跳转 App
│   │   ├── bootloader_platform.c   # 72 MHz 时钟、I2C1、SPI1 底层初始化
│   │   └── bootloader_update.c     # 事务搬运：读 EEPROM -> 校验 W25Q64 -> 擦写校验内部 Flash -> 清标志
│   └── MDK-ARM/Bootloader.uvprojx
│
├── OTA_Bpotloader/           # App 主程序 Keil 工程 (起始地址 0x08008000)
│   ├── Core/Src/main.c             # 外设初始化、OLED 显示版本号、循环调用 OTA_Process()
│   ├── APP/
│   │   ├── oled.c / oled.h         # SSD1306 I2C OLED 驱动
│   │   └── ota/
│   │       ├── ota.c / ota.h             # OTA 协议解析状态机（统一处理 Wi-Fi 与串口字节流）
│   │       ├── ota_transport.c / .h      # USART1 & USART3 双路 1024B 循环 DMA 接收缓冲
│   │       ├── wifi_ota.c / .h           # ESP8266 硬件复位、AT 入网、TCP Server、+IPD 拆包与回包
│   │       ├── w25q64.c / .h             # W25Q64 擦除与 256B 页读写驱动（Bootloader 共用）
│   │       ├── at24c02.c / .h            # AT24C02 事务记录读写与回读校验（Bootloader 共用）
│   │       ├── ota_config.h              # Bootloader 与 App 共享的分区、协议与 EEPROM 布局定义
│   │       └── wifi_config.h.example     # Wi-Fi 账号密码配置模板
│   └── MDK-ARM/OTA_Bpotloader.uvprojx
│
├── tools/                    # 配套 OTA 升级上位机 (Python)
│   ├── ota_sender.py               # Web 图形界面 + CLI，支持 Wi-Fi/串口双模、局域网扫描、向量表预检
│   ├── start_ota_gui.bat           # Windows 双击一键启动 Web 上位机
│   ├── requirements.txt            # 串口可选依赖 (pyserial)
│   └── README.md                   # 上位机详细说明
│
├── build.py                  # (可选) Keil 无界面命令行编译脚本
└── flash.py                  # (可选) 一键编译 + SWD / Wi-Fi / 串口烧录脚本
```

> 说明：`bootloader_code` 与 `OTA_Bpotloader` 共用 `w25q64.c`、`at24c02.c`、`ota_config.h` 及 HAL 外设驱动，请保持两个目录的相对路径不变，以免影响 Keil 工程编译。

### OTA 整体工作流程

```mermaid
flowchart LR
    A["PC 上位机<br/>(Wi-Fi TCP / 串口)"] -->|"1. START头 + 原始BIN"| B["App 主程序<br/>(0x08008000)"]
    B -->|"2. 暂存固件"| C["W25Q64 外部Flash"]
    B -->|"3. CRC通过写PENDING(0xA5)"| D["AT24C02 EEPROM"]
    D -->|"4. 软复位进入"| E["Bootloader<br/>(0x08000000)"]
    C -->|"5. 校验CRC与向量表<br/>擦写内部Flash并回读校验"| E
    E -->|"6. 清除标志(0x00)<br/>跳转 0x08008000"| F["新版 App 运行"]
```

---

## 三、通信协议与掉电保护

### 1. 传输协议（Wi-Fi TCP 5000 与 USART1 串口完全一致）

1. **起始帧头（13 字节）**：
   | 偏移 | 长度 | 内容 |
   | :--- | :--- | :--- |
   | `0..4` | 5 B | ASCII `"START"`（不区分大小写） |
   | `5..8` | 4 B | 固件总字节数（`uint32` 小端，范围 `1 ~ 491520`） |
   | `9..12` | 4 B | 固件 IEEE CRC32（`uint32` 小端，多项式 `0xEDB88320`） |

2. **握手响应（MCU → 上位机，ASCII 行）**：
   - `BUSY,EEPROM\n`：正在将 AT24C02 置为接收中状态（`0x5A`）
   - `BUSY,ERASE\n`：正在按固件长度擦除 W25Q64 对应 4 KB 扇区
   - `READY\n`：准备就绪，上位机此时开始下发固件

3. **固件数据流与结束**：
   - 上位机直接流式发送原始 `.bin` 字节（无额外分包头；Wi-Fi 默认按 `512 B / 58 ms` 节流以防 `USART3` 115200 波特率下 DMA 缓冲溢出）。
   - MCU 每攒满 256 B 写入一页 W25Q64 并累加计算 CRC32。
   - 收齐且 CRC32 匹配后，写入 AT24C02 `PENDING (0xA5)` 记录，回复 `DONE\n`，延时 100 ms 后执行 `NVIC_SystemReset()`。
   - 若发生异常，MCU 清除状态并返回 `ERR,LENGTH` / `ERR,FLASH` / `ERR,ERASE` / `ERR,CRC` / `ERR,RX_OVERFLOW` / `ERR,EEPROM*`。

### 2. EEPROM 事务与掉电保护

AT24C02 从地址 `0x00` 存储 20 字节 V2 记录（`Magic "OTA1"` + `Ver=2` + `State` + `Source` + `Length` + `ImageCRC32` + `RecordCRC32`），**状态字节始终最后写入**作为事务提交点：

- **传输阶段（`State = 0x5A RECEIVING`）**：若中途断网/断电，内部 Flash 中的旧 App 完全未动，重启后 Bootloader 直接忽略 `0x5A` 继续启动旧 App。
- **安装阶段（`State = 0xA5 PENDING`）**：Bootloader 擦写内部 Flash 期间不清除 `0xA5`，只有搬运完成后回读内部 Flash 的 CRC32 与向量表全部通过，才改写为 `0x00 EMPTY`。若刷写中途断电，下次上电会自动从 W25Q64 重新完整搬运。

---

## 四、使用步骤

### 1. 配置 Wi-Fi 参数
将 `OTA_Bpotloader/APP/ota/wifi_config.h.example` 复制并重命名为 `wifi_config.h`，填入与电脑处于同一局域网的 **2.4 GHz** Wi-Fi 名称与密码：
```c
#define WIFI_SSID       "你的WiFi名称"
#define WIFI_PASSWORD   "你的WiFi密码"
```
> `wifi_config.h` 已在 `.gitignore` 中忽略，防止误提交个人 Wi-Fi 密码。

### 2. 编译与首次烧录（仅首次需要有线调试器）
使用 Keil MDK（ARMCC V5）分别打开并编译两个工程（或在根目录运行 `py build.py all` 一键编译）：
1. **烧录 Bootloader**：打开 `bootloader_code/MDK-ARM/Bootloader.uvprojx`，使用 CMSIS-DAP / ST-Link 烧录到 `0x08000000`。
2. **烧录初始 App**：打开 `OTA_Bpotloader/MDK-ARM/OTA_Bpotloader.uvprojx`，烧录到 `0x08008000`（已配置链接地址 `0x08008000` 与 `fromelf` 自动生成 `.bin`）。

> **重要**：Keil 烧录设置中务必选择 **Erase Sectors（按扇区擦除）**，切勿勾选 Full Chip Erase（整片擦除），否则烧录 App 时会抹掉 Bootloader。BOOT0 保持接地（从内部 Flash 启动）。

### 3. 使用配套上位机进行无线 / 串口 OTA 升级

- **方式 A：Web 图形界面（推荐）**
  1. 确保电脑安装了 Python 3（Wi-Fi 升级零依赖；若用串口模式请先运行 `py -m pip install -r tools/requirements.txt`）。
  2. 双击运行 [`tools/start_ota_gui.bat`](tools/start_ota_gui.bat)（或终端执行 `py tools/ota_sender.py`），浏览器会自动打开上位机页面。
  3. **Wi-Fi 升级**：点击 **“局域网扫描设备”** 自动发现 ESP8266 IP（或手动填入 / 从 USART1 串口捕获 IP），拖入新编译的 App `.bin`（如 `OTA_Bpotloader/bin/OTA_Bpotloader.bin`），点击 **“开始无线 OTA 升级”**。
  4. **串口升级**：切到 **“USART1 串口升级”** 标签页，选择 USB-TTL 端口并发送 `.bin`。

- **方式 B：命令行一键升级**
  ```powershell
  # 扫描局域网 ESP8266
  py tools/ota_sender.py --scan

  # Wi-Fi 无线升级指定 .bin
  py tools/ota_sender.py --wifi 192.168.1.105:5000 OTA_Bpotloader/bin/OTA_Bpotloader.bin

  # 串口升级指定 .bin
  py tools/ota_sender.py --serial COM5 OTA_Bpotloader/bin/OTA_Bpotloader.bin

  # 开发者快捷命令：自动增量编译 App 并扫描局域网 Wi-Fi 烧录
  py flash.py -b --wifi auto
  ```

---

## 五、运行现象

1. **正常上电启动**：
   - Bootloader 检测到无待升级任务且 `0x08008000` 向量表合法，立即跳转 App。
   - **OLED 屏幕**亮起并显示当前固件标识（默认：`appcode v4 autowifi runing`）。
   - **USART1（115200）**依次打印 ESP8266 入网状态、模块 IP 与就绪提示：
     ```text
     WiFi: joining access point...
     WiFi TCP server ready; module address:
     +CIFSR:STAIP,"192.168.x.x"
     OTA READY
     ```
2. **OTA 升级过程**：
   - 上位机依次推进 5 个阶段：`建立连接 → 发送 START → 擦除暂存区 → 传输 BIN → 校验并复位`，日志区实时显示 `BUSY,EEPROM`、`BUSY,ERASE`、`READY`、传输进度与速率（Wi-Fi 默认约 `8.8 KB/s`）。
   - 传输完成收到 `DONE` 后，开发板自动复位；Bootloader 耗时约 1~2 秒完成内部 Flash 擦除、拷贝与校验并自动拉起新 App。
3. **验证升级生效**：
   - 修改 `OTA_Bpotloader/Core/Src/main.c` 中 `OLED_ShowString(...)` 的显示文字（例如改成 `appcode v5 ok`），重新编译生成 `.bin` 并通过上位机无线下发；开发板重启后 OLED 刷新为新文字即升级成功。
4. **异常现象与排查**：
   - 若 USART1 打印 `OTA NOFLASH`：检查 W25Q64 接线（`SPI1` 及 `PA4` 片选）。
   - 若上电 OLED 无显示且无串口输出：说明 `0x08008000` 无合法 App 或更新校验失败，Bootloader 停留在 `WFI` 安全死循环中，可连接调试器排查。
