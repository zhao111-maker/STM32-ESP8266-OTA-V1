"""STM32 + ESP8266 Wi-Fi (TCP) & UART App OTA 上位机程序.

适配工程协议 (OTA_Bpotloader / bootloader_code):
- ESP8266 工作在 STA + TCP Server 模式 (默认端口 5000, AT+CIPMUX=1, USART3 115200 8N1)
- 帧头 (13 字节): ASCII "START" + uint32_le(length) + uint32_le(crc32)
- 握手状态行: BUSY,EEPROM -> BUSY,ERASE -> READY -> (发送原始 BIN 流) -> DONE / ERR,*
- App 链接地址校验: MSP 位于 0x20000001..0x20010000 (8字节对齐), Reset 位于 0x08008000..0x0807FFFF (Thumb)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import pathlib
import re
import select
import socket
import struct
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
import webbrowser
import zlib

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None


APP_BASE_ADDRESS = 0x08008000
APP_END_ADDRESS = 0x08080000
APP_MAX_SIZE = APP_END_ADDRESS - APP_BASE_ADDRESS  # 0x78000 (491,520 bytes)
SRAM_BASE_ADDRESS = 0x20000000
SRAM_END_ADDRESS = 0x20010000

DEFAULT_WIFI_PORT = 5000
BAUD_RATE = 115200
SERIAL_CHUNK_SIZE = 1024
CONNECT_TIMEOUT_SECONDS = 6.0
READY_TIMEOUT_SECONDS = 180.0
DONE_TIMEOUT_SECONDS = 30.0
HTTP_BODY_LIMIT = APP_MAX_SIZE

# 针对 ESP8266 AT 固件 (115200 波特率无硬件流控 + MCU 1024B DMA 环形缓冲) 的分包速率配置:
# 512B 数据包加上 "+IPD,0,512:" 头部约 523B < 1024B DMA 缓冲，115200 波特率串口耗时约 45.4ms，
# 加上 W25Q64 两次页编程 (~1.5ms)，58ms 周期 (~8.8 KB/s) 可确保零溢出、零丢包。
WIFI_PROFILES: dict[str, tuple[int, float, str]] = {
    "conservative": (256, 0.036, "弱网兼容 (~7.1 KB/s, 256B/包)"),
    "stable": (512, 0.058, "稳定推荐 (~8.8 KB/s, 512B/包)"),
    "standard": (512, 0.050, "标准高速 (~10.2 KB/s, 512B/包)"),
    "fast": (1024, 0.0, "全速流控 (仅依赖 TCP 窗口, 1024B/包)"),
}

MCU_ERROR_DESCRIPTIONS: dict[str, str] = {
    "ERR,FLASH": "外部 Flash (W25Q64) 未就绪或页编程失败，请检查 SPI1 / W25Q64 硬件连接",
    "ERR,LENGTH": f"固件长度越界（MCU 要求 1 ~ {APP_MAX_SIZE} 字节）",
    "ERR,ERASE": "W25Q64 扇区擦除失败",
    "ERR,CRC": "MCU 接收完成但 CRC32 校验不匹配，已自动丢弃本次数据",
    "ERR,RX_OVERFLOW": "MCU 串口 DMA 缓冲区溢出（建议切换为“稳定推荐”或“弱网兼容”速率模式，复位开发板后重试）",
    "ERR,EEPROM": "AT24C02 EEPROM 写入升级状态失败",
    "ERR,EEPROM,ARG": "AT24C02 参数错误",
    "ERR,EEPROM,WRITE": "AT24C02 I2C 写入失败",
    "ERR,EEPROM,READY": "AT24C02 等待就绪超时",
    "ERR,EEPROM,READ": "AT24C02 I2C 回读失败",
    "ERR,EEPROM,VERIFY": "AT24C02 回读数据校验不一致",
    "ERR,EEPROM,UNKNOWN": "AT24C02 未知错误",
}


def inspect_firmware(image: bytes) -> dict:
    """计算固件 CRC32 并按 Bootloader 相同规则校验 Cortex-M3 向量表."""
    size = len(image)
    crc32 = zlib.crc32(image) & 0xFFFFFFFF
    result = {
        "size": size,
        "crc32": f"{crc32:08X}",
        "crc32_int": crc32,
        "size_valid": 0 < size <= APP_MAX_SIZE,
        "vector_valid": False,
        "msp": None,
        "reset_handler": None,
        "warning": "",
    }
    if size < 8:
        result["warning"] = "文件小于 8 字节，不包含有效的 Cortex-M3 中断向量表。"
        return result
    if size > APP_MAX_SIZE:
        result["warning"] = f"文件大小 ({size} 字节) 超出 App 分区上限 {APP_MAX_SIZE} 字节 (480 KB)。"
        return result

    msp, reset = struct.unpack_from("<II", image, 0)
    reset_addr = reset & ~1
    result["msp"] = f"0x{msp:08X}"
    result["reset_handler"] = f"0x{reset:08X}"

    msp_ok = (SRAM_BASE_ADDRESS < msp <= SRAM_END_ADDRESS) and ((msp & 0x7) == 0)
    thumb_ok = (reset & 1) == 1
    addr_ok = APP_BASE_ADDRESS <= reset_addr < APP_END_ADDRESS

    if msp_ok and thumb_ok and addr_ok:
        result["vector_valid"] = True
        return result

    reasons: list[str] = []
    if not msp_ok:
        reasons.append(f"栈顶 MSP (0x{msp:08X}) 不在有效 SRAM 范围 0x20000008..0x20010000 或未 8 字节对齐")
    if not thumb_ok:
        reasons.append(f"Reset_Handler (0x{reset:08X}) 未置位 Thumb 标志位")
    if not addr_ok:
        if 0x08000000 <= reset_addr < APP_BASE_ADDRESS:
            reasons.append(
                f"Reset_Handler (0x{reset:08X}) 位于 Bootloader 区 (0x08000000..0x08007FFF)！"
                "请将 Keil IROM1 / 散列文件起始地址改为 0x08008000 后重新编译"
            )
        else:
            reasons.append(
                f"Reset_Handler (0x{reset:08X}) 不在 App Flash 区间 0x08008000..0x0807FFFF"
            )
    result["warning"] = "；".join(reasons)
    return result


def explain_mcu_error(line_text: str) -> str:
    detail = MCU_ERROR_DESCRIPTIONS.get(line_text.strip())
    if detail:
        return f"{line_text}（{detail}）"
    return line_text


def _is_rfc1918(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ipaddress.AddressValueError:
        return False
    return (
        addr in ipaddress.IPv4Network("10.0.0.0/8")
        or addr in ipaddress.IPv4Network("172.16.0.0/12")
        or addr in ipaddress.IPv4Network("192.168.0.0/16")
    )


def get_local_lan_ips() -> list[str]:
    """获取本机真实局域网 IPv4 地址（优先 WLAN / 物理网卡，自动过滤 Clash TUN / VMware / WSL 等虚拟网卡）."""
    found: list[str] = []
    virtual_keywords = (
        "VMWARE",
        "VMNET",
        "VETHERNET",
        "WSL",
        "HYPER-V",
        "VIRTUALBOX",
        "META",
        "CLASH",
        "SING-BOX",
        "MIHOMO",
        "TUN",
        "TAP",
        "TAILSCALE",
        "ZEROTIER",
        "LOOPBACK",
    )

    if sys.platform == "win32":
        import subprocess

        ps_cmd = (
            "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
            "ForEach-Object { \"$($_.InterfaceAlias)|$($_.IPAddress)\" }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=4,
            )
            wifi_ips: list[str] = []
            other_real_ips: list[str] = []
            for raw in proc.stdout.splitlines():
                if "|" not in raw:
                    continue
                alias, ip_val = (x.strip() for x in raw.split("|", 1))
                if not _is_rfc1918(ip_val):
                    continue
                alias_upper = alias.upper()
                if any(vk in alias_upper for vk in virtual_keywords):
                    continue
                if any(wk in alias_upper for wk in ("WLAN", "WI-FI", "WIFI", "无线")):
                    if ip_val not in wifi_ips:
                        wifi_ips.append(ip_val)
                else:
                    if ip_val not in other_real_ips:
                        other_real_ips.append(ip_val)
            found.extend(wifi_ips)
            for item in other_real_ips:
                if item not in found:
                    found.append(item)
            if found:
                return found
        except Exception:
            pass

    def _add(ip_str: str) -> None:
        if _is_rfc1918(ip_str) and ip_str not in found:
            found.append(ip_str)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("223.5.5.5", 80))
            _add(probe.getsockname()[0])
    except OSError:
        pass

    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
        for item in ips:
            _add(item)
    except OSError:
        pass

    return found


def _find_source_bind_addr(target_host: str) -> tuple[str, int] | None:
    """若目标 IP 与本机某张物理局域网网卡同网段，显式绑定该网卡源地址，绕过 Clash/Mihomo TUN 虚拟网卡透明劫持."""
    try:
        target_ip = ipaddress.IPv4Address(target_host)
    except ipaddress.AddressValueError:
        return None
    if target_ip.is_loopback:
        return None
    for local_ip_str in get_local_lan_ips():
        try:
            net = ipaddress.IPv4Network(f"{local_ip_str}/24", strict=False)
            if target_ip in net:
                return (local_ip_str, 0)
        except ValueError:
            continue
    return None


def tcp_ping_host(
    host: str,
    port: int,
    timeout: float = 1.5,
    source_address: tuple[str, int] | None = None,
) -> tuple[bool, float, str]:
    """测试目标 ESP8266 TCP 端口连通性（绑定物理网卡源 IP 绕过 TUN 劫持，仅握手即断开，不影响 MCU 状态机）."""
    bind_addr = source_address if source_address is not None else _find_source_bind_addr(host)
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout, source_address=bind_addr):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return True, round(elapsed_ms, 1), "连接成功"
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, round(elapsed_ms, 1), str(exc)


def scan_lan_for_esp8266(port: int = DEFAULT_WIFI_PORT, subnet_hint: str = "", timeout: float = 0.95) -> dict:
    """并发扫描局域网 /24 网段内开放指定 TCP 端口 (默认 5000) 的真实设备 (0.95s 兼容手机热点与 ESP8266 Modem-Sleep 唤醒)."""
    local_ips = get_local_lan_ips()
    # 记录 prefix -> 本机源网卡 IP，用于显式 bind 绕过 TUN 代理假阳性
    prefix_to_src: dict[str, tuple[str, int] | None] = {}
    prefixes: list[str] = []

    for ip_str in local_ips:
        prefix = ".".join(ip_str.split(".")[:3])
        if prefix not in prefix_to_src:
            prefix_to_src[prefix] = (ip_str, 0)

    hint = subnet_hint.strip()
    if hint:
        parts = hint.split(".")
        if len(parts) >= 3 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts[:3]):
            hint_prefix = ".".join(parts[:3])
            prefixes.append(hint_prefix)
            prefix_to_src.setdefault(hint_prefix, None)

    for ip_str in local_ips:
        prefix = ".".join(ip_str.split(".")[:3])
        if prefix not in prefixes:
            prefixes.append(prefix)

    if not prefixes:
        return {"local_ips": [], "scanned_prefixes": [], "devices": [], "error": "未能识别本机局域网网段，请手动输入网段前缀或设备 IP。"}

    devices: list[dict] = []
    skip_set = set(local_ips)

    # 默认先扫首选物理无线网卡网段；若无结果再扫备选物理网卡网段
    for prefix in prefixes[:2]:
        src_bind = prefix_to_src.get(prefix)
        candidates = [
            (f"{prefix}.{host_id}", src_bind)
            for host_id in range(1, 255)
            if f"{prefix}.{host_id}" not in skip_set
        ]

        def _probe(item: tuple[str, tuple[str, int] | None]) -> dict | None:
            target_ip, bind_ip = item
            ok, rtt_ms, _ = tcp_ping_host(target_ip, port, timeout=timeout, source_address=bind_ip)
            if ok:
                return {"ip": target_ip, "port": port, "rtt_ms": rtt_ms}
            return None

        with ThreadPoolExecutor(max_workers=20) as pool:
            futures = [pool.submit(_probe, item) for item in candidates]
            for fut in as_completed(futures):
                res = fut.result()
                if res is not None:
                    devices.append(res)
        if devices:
            scanned = [f"{prefix}.0/24"]
            break
    else:
        scanned = [f"{p}.0/24" for p in prefixes[:2]]

    devices.sort(key=lambda d: [int(x) for x in d["ip"].split(".")])
    return {
        "local_ips": local_ips,
        "scanned_prefixes": scanned,
        "devices": devices,
    }


class _TcpTransport:
    """ESP8266 TCP 客户端传输层封装（自动绑定同网段物理网卡源地址以绕过 TUN 代理）."""

    def __init__(self, host: str, port: int, timeout: float = CONNECT_TIMEOUT_SECONDS) -> None:
        self.host = host
        self.port = port
        bind_addr = _find_source_bind_addr(host)
        self.sock = socket.create_connection((host, port), timeout=timeout, source_address=bind_addr)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(0.2)
        self._rx_buf = bytearray()

    def write_all(self, data: bytes | memoryview) -> None:
        self.sock.sendall(data)

    def poll_lines(self) -> list[str]:
        lines: list[str] = []
        while True:
            readable, _, _ = select.select([self.sock], [], [], 0.0)
            if not readable:
                break
            chunk = self.sock.recv(1024)
            if not chunk:
                if self._rx_buf:
                    break
                raise ConnectionError("ESP8266 TCP 连接已被远端关闭。")
            self._rx_buf.extend(chunk)
            if len(self._rx_buf) > 8192:
                break
        while b"\n" in self._rx_buf:
            idx = self._rx_buf.index(b"\n")
            raw = bytes(self._rx_buf[:idx]).rstrip(b"\r")
            del self._rx_buf[: idx + 1]
            text = raw.decode("ascii", errors="replace").strip()
            if text:
                lines.append(text)
        return lines

    def read_line(self, timeout_s: float, cancel_event: threading.Event | None = None) -> str | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("用户已取消升级任务。")
            while b"\n" in self._rx_buf:
                idx = self._rx_buf.index(b"\n")
                raw = bytes(self._rx_buf[:idx]).rstrip(b"\r")
                del self._rx_buf[: idx + 1]
                text = raw.decode("ascii", errors="replace").strip()
                if text:
                    return text
            wait_step = min(0.2, max(0.01, deadline - time.monotonic()))
            readable, _, _ = select.select([self.sock], [], [], wait_step)
            if not readable:
                continue
            try:
                chunk = self.sock.recv(1024)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("等待 MCU 响应期间 ESP8266 TCP 连接已断开。")
            self._rx_buf.extend(chunk)
        return None

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class _SerialTransport:
    """USART1 串口传输层封装."""

    def __init__(self, port_name: str, baudrate: int = BAUD_RATE) -> None:
        if serial is None:
            raise RuntimeError("当前环境未安装 pyserial，无法使用串口模式（Wi-Fi 模式不受影响）。")
        self.dev = serial.Serial(
            port=port_name,
            baudrate=baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.2,
            write_timeout=10,
        )
        self._rx_buf = bytearray()

    def reset_input(self) -> None:
        self.dev.reset_input_buffer()
        self._rx_buf.clear()

    def write_all(self, data: bytes | memoryview) -> None:
        view = memoryview(data)
        written = 0
        while written < len(view):
            count = self.dev.write(view[written:])
            if count is None or count <= 0:
                raise RuntimeError("串口写入阻塞或无响应。")
            written += count

    def flush(self) -> None:
        self.dev.flush()

    def poll_lines(self) -> list[str]:
        waiting = getattr(self.dev, "in_waiting", 0)
        if waiting:
            self._rx_buf.extend(self.dev.read(waiting))
        lines: list[str] = []
        while b"\n" in self._rx_buf:
            idx = self._rx_buf.index(b"\n")
            raw = bytes(self._rx_buf[:idx]).rstrip(b"\r")
            del self._rx_buf[: idx + 1]
            text = raw.decode("ascii", errors="replace").strip()
            if text:
                lines.append(text)
        return lines

    def read_line(self, timeout_s: float, cancel_event: threading.Event | None = None) -> str | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("用户已取消升级任务。")
            while b"\n" in self._rx_buf:
                idx = self._rx_buf.index(b"\n")
                raw = bytes(self._rx_buf[:idx]).rstrip(b"\r")
                del self._rx_buf[: idx + 1]
                text = raw.decode("ascii", errors="replace").strip()
                if text:
                    return text
            chunk = self.dev.read(256)
            if chunk:
                self._rx_buf.extend(chunk)
        return None

    def close(self) -> None:
        try:
            self.dev.close()
        except Exception:
            pass


PAGE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>STM32 + ESP8266 OTA 无线升级上位机</title>
<style>
  :root {
    --bg: #f0f4f9;
    --card: #ffffff;
    --border: #dde4ee;
    --text: #1b2432;
    --muted: #5d6b82;
    --primary: #1668dc;
    --primary-hover: #1154b4;
    --success: #13854e;
    --success-bg: #eaf8f0;
    --warn: #b56408;
    --warn-bg: #fff7e6;
    --danger: #c42b1c;
    --danger-bg: #fef0ef;
    font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
    color: var(--text);
    background: var(--bg);
  }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 24px 16px 40px; }
  .container { max-width: 880px; margin: 0 auto; }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 24px 26px;
    box-shadow: 0 10px 30px rgba(22, 42, 74, 0.06);
    margin-bottom: 16px;
  }
  .header { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 18px; }
  h1 { font-size: 22px; margin: 0 0 5px; display: flex; align-items: center; gap: 10px; }
  .badge {
    font-size: 12px; font-weight: 600; padding: 3px 9px; border-radius: 999px;
    background: #e8f1ff; color: var(--primary);
  }
  .sub { color: var(--muted); font-size: 13.5px; margin: 0; }

  .tabs { display: flex; gap: 8px; background: #edf2f8; padding: 5px; border-radius: 11px; margin-bottom: 18px; }
  .tab {
    flex: 1; text-align: center; padding: 9px 14px; border-radius: 8px; border: 0;
    background: transparent; color: var(--muted); font: inherit; font-weight: 600; cursor: pointer;
    transition: all .15s ease;
  }
  .tab.active { background: #fff; color: var(--primary); box-shadow: 0 2px 8px rgba(18, 36, 62, 0.08); }

  .section-box {
    background: #f8fafd; border: 1px solid #e4ebf4; border-radius: 12px; padding: 16px 18px; margin-bottom: 16px;
  }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin: 10px 0; }
  .row:first-child { margin-top: 0; }
  .row:last-child { margin-bottom: 0; }
  label.field-label { font-weight: 600; min-width: 88px; font-size: 14px; }
  input[type=text], input[type=number], select {
    font: inherit; font-size: 14px; padding: 8px 11px; border: 1px solid #c7d2e0;
    border-radius: 8px; background: #fff; color: var(--text);
  }
  input[type=text]:focus, input[type=number]:focus, select:focus {
    outline: none; border-color: var(--primary); box-shadow: 0 0 0 3px rgba(22,104,220,0.14);
  }
  .ip-input { width: 195px; font-family: Consolas, monospace; }
  .port-input { width: 92px; font-family: Consolas, monospace; }

  button {
    font: inherit; font-size: 14px; font-weight: 600; border: 0; border-radius: 8px;
    padding: 9px 15px; background: var(--primary); color: #fff; cursor: pointer;
    transition: background .15s ease, opacity .15s ease;
  }
  button:hover:not(:disabled) { background: var(--primary-hover); }
  button.secondary { background: #e8eef6; color: #24344b; }
  button.secondary:hover:not(:disabled) { background: #dbe4f0; }
  button.danger { background: var(--danger); color: #fff; }
  button.danger:hover:not(:disabled) { background: #a52215; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }

  .dropzone {
    border: 2px dashed #c4d1e2; border-radius: 12px; padding: 18px; text-align: center;
    background: #fafcff; cursor: pointer; transition: all .15s ease; margin-bottom: 14px;
  }
  .dropzone:hover, .dropzone.dragover { border-color: var(--primary); background: #f0f6ff; }
  .dropzone input[type=file] { display: none; }
  .drop-title { font-weight: 600; font-size: 15px; margin-bottom: 4px; }
  .drop-hint { font-size: 12.5px; color: var(--muted); }

  .meta-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 10px; margin-bottom: 12px;
  }
  .meta-item {
    background: #f8fafd; border: 1px solid #e4ebf4; border-radius: 9px; padding: 10px 12px;
  }
  .meta-k { font-size: 12px; color: var(--muted); margin-bottom: 3px; }
  .meta-v { font-size: 14px; font-weight: 600; font-family: Consolas, "Microsoft YaHei", monospace; word-break: break-all; }

  .alert {
    padding: 10px 13px; border-radius: 9px; font-size: 13.5px; line-height: 1.5; margin-bottom: 12px; display: none;
  }
  .alert.ok { display: block; background: var(--success-bg); color: var(--success); border: 1px solid #bfe8cf; }
  .alert.warn { display: block; background: var(--warn-bg); color: var(--warn); border: 1px solid #f6d89e; }
  .alert.err { display: block; background: var(--danger-bg); color: var(--danger); border: 1px solid #f5c2be; }

  .steps-bar {
    display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; margin: 14px 0;
  }
  .step-pill {
    text-align: center; font-size: 12.5px; padding: 7px 6px; border-radius: 8px;
    background: #eef2f7; color: var(--muted); font-weight: 600; border: 1px solid transparent;
  }
  .step-pill.active { background: #e8f1ff; color: var(--primary); border-color: #b5d2ff; }
  .step-pill.done { background: var(--success-bg); color: var(--success); border-color: #bfe8cf; }
  .step-pill.fail { background: var(--danger-bg); color: var(--danger); border-color: #f5c2be; }

  .progress-wrap {
    background: #e6ecf4; height: 14px; border-radius: 999px; overflow: hidden; margin: 10px 0 8px;
  }
  .progress-fill {
    height: 100%; width: 0%; background: linear-gradient(90deg, #1668dc, #2986ff);
    transition: width .2s ease;
  }
  .progress-fill.done { background: linear-gradient(90deg, #13854e, #1ea966); }
  .progress-fill.fail { background: var(--danger); }

  .metrics-row {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
    font-size: 13px; color: var(--muted); gap: 8px;
  }
  #statusText { font-weight: 600; color: var(--text); font-size: 14px; }
  #statusText.ok { color: var(--success); }
  #statusText.err { color: var(--danger); }

  .scan-list { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
  .scan-chip {
    font-size: 12.5px; font-family: Consolas, monospace; padding: 5px 10px;
    border-radius: 999px; background: #e8f1ff; color: var(--primary);
    border: 1px solid #bcd6ff; cursor: pointer;
  }
  .scan-chip:hover { background: #d6e7ff; }

  .log-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
  .log-header h3 { margin: 0; font-size: 15px; }
  #log {
    height: 220px; overflow: auto; background: #0f172a; color: #dbe7f5;
    border-radius: 10px; padding: 12px 14px; font: 12.5px/1.55 Consolas, "Courier New", monospace;
    white-space: pre-wrap;
  }
  .hint-box { font-size: 12.5px; color: var(--muted); line-height: 1.65; margin-top: 10px; }
  code { background: #eef2f8; padding: 1px 5px; border-radius: 4px; font-family: Consolas, monospace; }
</style>
</head>
<body>
<div class="container">
  <div class="card">
    <div class="header">
      <div>
        <h1>STM32 + ESP8266 App OTA 上位机 <span class="badge">TCP 5000 / USART1 双模</span></h1>
        <p class="sub">适配本工程 ESP8266 AT TCP Server 协议：发送 13 字节 START 帧头 → 等待擦除 W25Q64 回复 READY → 流式下发 BIN → CRC32 校验并自动复位升级</p>
      </div>
    </div>

    <div class="tabs">
      <button id="tabWifi" class="tab active" type="button">Wi-Fi 无线升级 (ESP8266 TCP)</button>
      <button id="tabSerial" class="tab" type="button">USART1 串口升级 (USB-TTL)</button>
    </div>

    <!-- Wi-Fi 配置面板 -->
    <div id="wifiPanel" class="section-box">
      <div class="row">
        <label class="field-label" for="wifiHost">ESP8266 IP</label>
        <input id="wifiHost" class="ip-input" type="text" placeholder="例如 192.168.1.105">
        <label for="wifiPort" style="font-weight:600;font-size:14px">端口</label>
        <input id="wifiPort" class="port-input" type="number" min="1" max="65535" value="5000">
        <button id="btnPing" class="secondary" type="button">测试连接</button>
        <button id="btnScan" class="secondary" type="button">局域网扫描设备</button>
      </div>
      <div id="scanResultRow" style="display:none">
        <div style="font-size:12.5px;color:var(--muted)" id="scanSummary"></div>
        <div id="scanChips" class="scan-list"></div>
      </div>
      <div class="row">
        <label class="field-label" for="wifiProfile">发送速率</label>
        <select id="wifiProfile" style="min-width:270px">
          <option value="stable" selected>稳定推荐 (~8.8 KB/s，512B/包，防 DMA 溢出)</option>
          <option value="standard">标准高速 (~10.2 KB/s，512B/包)</option>
          <option value="conservative">弱网兼容 (~7.1 KB/s，256B/包，信号弱时选用)</option>
          <option value="fast">全速模式 (1024B/包，仅依赖 TCP 窗口流控)</option>
        </select>
        <span style="font-size:12.5px;color:var(--muted)">匹配 USART3 115200 波特率与 1024B DMA 缓冲</span>
      </div>
      <div class="row" style="border-top:1px dashed #dce5f0;padding-top:10px;margin-top:12px">
        <span style="font-size:12.5px;color:var(--muted)">不知道模块 IP？除了上方“局域网扫描”，若接了 PA9/PA10 串口也可一键读取启动日志：</span>
        <select id="sniffPort" style="min-width:165px;padding:6px 9px;font-size:13px"><option value="">选择辅助串口…</option></select>
        <button id="btnSniffIp" class="secondary" type="button" style="padding:6px 11px;font-size:13px">从串口捕获 IP</button>
      </div>
    </div>

    <!-- 串口配置面板 -->
    <div id="serialPanel" class="section-box" style="display:none">
      <div class="row">
        <label class="field-label" for="serialPort">通信串口</label>
        <select id="serialPort" style="min-width:280px"><option value="">正在读取串口…</option></select>
        <button id="btnRefreshPorts" class="secondary" type="button">刷新端口</button>
        <span style="font-size:13px;color:var(--muted)">115200 波特率，8N1（PA9 TX / PA10 RX）</span>
      </div>
    </div>

    <!-- BIN 文件选择与解析 -->
    <div id="dropzone" class="dropzone">
      <input id="fileInput" type="file" accept=".bin,application/octet-stream">
      <div class="drop-title" id="dropTitle">点击选择或拖拽 App 固件 (.bin) 到此处</div>
      <div class="drop-hint">要求链接起始地址 <code>0x08008000</code>，最大允许 <code>491,520</code> 字节 (480 KB)</div>
    </div>

    <div class="meta-grid">
      <div class="meta-item">
        <div class="meta-k">文件大小 / 容量占用</div>
        <div class="meta-v" id="metaSize">—</div>
      </div>
      <div class="meta-item">
        <div class="meta-k">IEEE CRC32</div>
        <div class="meta-v" id="metaCrc">—</div>
      </div>
      <div class="meta-item">
        <div class="meta-k">栈顶指针 (MSP)</div>
        <div class="meta-v" id="metaMsp">—</div>
      </div>
      <div class="meta-item">
        <div class="meta-k">复位向量 (Reset_Handler)</div>
        <div class="meta-v" id="metaReset">—</div>
      </div>
    </div>

    <div id="vectorAlert" class="alert"></div>

    <div id="overrideRow" class="row" style="display:none;margin-bottom:10px">
      <label style="font-size:13px;color:var(--danger);cursor:pointer;display:flex;align-items:center;gap:6px">
        <input id="forceUpload" type="checkbox">
        我已知晓向量表异常可能导致 Bootloader 拒绝启动，仍强制发送
      </label>
    </div>

    <!-- 操作按钮 -->
    <div class="row" style="gap:12px">
      <button id="btnSend" type="button" disabled style="padding:11px 24px;font-size:15px">开始无线 OTA 升级</button>
      <button id="btnCancel" class="danger" type="button" style="display:none;padding:11px 18px">取消传输</button>
    </div>

    <!-- 阶段进度指示器 -->
    <div class="steps-bar">
      <div class="step-pill" id="step1">1. 建立连接</div>
      <div class="step-pill" id="step2">2. 发送 START</div>
      <div class="step-pill" id="step3">3. 擦除暂存区</div>
      <div class="step-pill" id="step4">4. 传输 BIN</div>
      <div class="step-pill" id="step5">5. 校验并复位</div>
    </div>

    <div class="progress-wrap">
      <div id="progressFill" class="progress-fill"></div>
    </div>
    <div class="metrics-row">
      <span id="statusText">请选择固件文件并配置目标设备。</span>
      <span id="metricsText">0% · 0 / 0 字节</span>
    </div>

    <div class="hint-box">
      提示：电脑需与 ESP8266 连接至同一 2.4GHz Wi-Fi（工程 <code>wifi_config.h</code> 中配置的路由热点）。传输完成收到 <code>DONE</code> 后，STM32 会自动软复位并由 Bootloader 将 W25Q64 固件搬运至内部 Flash <code>0x08008000</code>。
    </div>
  </div>

  <div class="card" style="padding:18px 24px">
    <div class="log-header">
      <h3>实时通信日志</h3>
      <button id="btnClearLog" class="secondary" type="button" style="padding:5px 12px;font-size:12.5px">清空日志</button>
    </div>
    <div id="log"></div>
  </div>
</div>

<script>
const $ = s => document.querySelector(s);
let mode = 'wifi';
let selectedFile = null;
let fileCheckOk = false;
let fileSizeValid = false;
let pollTimer = null;

const tabWifi = $('#tabWifi');
const tabSerial = $('#tabSerial');
const wifiPanel = $('#wifiPanel');
const serialPanel = $('#serialPanel');
const wifiHost = $('#wifiHost');
const wifiPort = $('#wifiPort');
const wifiProfile = $('#wifiProfile');
const serialPort = $('#serialPort');
const sniffPort = $('#sniffPort');
const fileInput = $('#fileInput');
const dropzone = $('#dropzone');
const btnSend = $('#btnSend');
const btnCancel = $('#btnCancel');
const progressFill = $('#progressFill');
const statusText = $('#statusText');
const metricsText = $('#metricsText');
const logEl = $('#log');
const vectorAlert = $('#vectorAlert');
const overrideRow = $('#overrideRow');
const forceUpload = $('#forceUpload');

// 恢复上次使用的参数
wifiHost.value = localStorage.getItem('ota_wifi_host') || '';
wifiPort.value = localStorage.getItem('ota_wifi_port') || '5000';
wifiProfile.value = localStorage.getItem('ota_wifi_profile') || 'stable';

function savePrefs() {
  localStorage.setItem('ota_wifi_host', wifiHost.value.trim());
  localStorage.setItem('ota_wifi_port', wifiPort.value.trim());
  localStorage.setItem('ota_wifi_profile', wifiProfile.value);
}
wifiHost.addEventListener('change', savePrefs);
wifiPort.addEventListener('change', savePrefs);
wifiProfile.addEventListener('change', savePrefs);

function addLog(text) {
  const ts = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  logEl.textContent += `[${ts}] ${text}\n`;
  logEl.scrollTop = logEl.scrollHeight;
}

$('#btnClearLog').addEventListener('click', () => { logEl.textContent = ''; });

function setMode(nextMode) {
  mode = nextMode;
  tabWifi.classList.toggle('active', mode === 'wifi');
  tabSerial.classList.toggle('active', mode === 'serial');
  wifiPanel.style.display = mode === 'wifi' ? '' : 'none';
  serialPanel.style.display = mode === 'serial' ? '' : 'none';
  btnSend.textContent = mode === 'wifi' ? '开始无线 OTA 升级' : '开始串口 OTA 升级';
  updateSendButton();
}
tabWifi.addEventListener('click', () => setMode('wifi'));
tabSerial.addEventListener('click', () => setMode('serial'));

function crc32Bytes(bytes) {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    crc ^= bytes[i];
    for (let bit = 0; bit < 8; bit++) {
      crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function readU32LE(bytes, offset) {
  return (bytes[offset] | (bytes[offset + 1] << 8) | (bytes[offset + 2] << 16) | (bytes[offset + 3] << 24)) >>> 0;
}

function formatHex32(val) {
  return '0x' + val.toString(16).toUpperCase().padStart(8, '0');
}

function resetStageBar() {
  for (let i = 1; i <= 5; i++) {
    $('#step' + i).className = 'step-pill';
  }
  progressFill.className = 'progress-fill';
  progressFill.style.width = '0%';
}

function renderStageBar(stage, finished, success) {
  for (let i = 1; i <= 5; i++) {
    const el = $('#step' + i);
    el.className = 'step-pill';
    if (finished && success) {
      el.classList.add('done');
    } else if (finished && !success) {
      if (i < stage) el.classList.add('done');
      else if (i === stage) el.classList.add('fail');
    } else {
      if (i < stage) el.classList.add('done');
      else if (i === stage) el.classList.add('active');
    }
  }
  progressFill.className = 'progress-fill' + (finished ? (success ? ' done' : ' fail') : '');
}

function updateSendButton() {
  if (pollTimer) {
    btnSend.disabled = true;
    return;
  }
  const fileAllowed = selectedFile && fileSizeValid && (fileCheckOk || forceUpload.checked);
  if (!fileAllowed) {
    btnSend.disabled = true;
    return;
  }
  if (mode === 'wifi') {
    btnSend.disabled = !wifiHost.value.trim();
  } else {
    btnSend.disabled = !serialPort.value;
  }
}

wifiHost.addEventListener('input', updateSendButton);
serialPort.addEventListener('change', updateSendButton);
forceUpload.addEventListener('change', updateSendButton);

async function inspectSelectedFile(file) {
  selectedFile = file || null;
  fileCheckOk = false;
  fileSizeValid = false;
  forceUpload.checked = false;
  overrideRow.style.display = 'none';
  vectorAlert.className = 'alert';
  vectorAlert.textContent = '';

  if (!selectedFile) {
    $('#dropTitle').textContent = '点击选择或拖拽 App 固件 (.bin) 到此处';
    $('#metaSize').textContent = '—';
    $('#metaCrc').textContent = '—';
    $('#metaMsp').textContent = '—';
    $('#metaReset').textContent = '—';
    updateSendButton();
    return;
  }

  $('#dropTitle').textContent = `已选择：${selectedFile.name}`;
  const size = selectedFile.size;
  const pct = (size * 100 / 491520).toFixed(1);
  $('#metaSize').textContent = `${size.toLocaleString()} B (${(size / 1024).toFixed(2)} KB · ${pct}%)`;

  if (size < 8 || size > 491520) {
    $('#metaCrc').textContent = '—';
    $('#metaMsp').textContent = '—';
    $('#metaReset').textContent = '—';
    vectorAlert.className = 'alert err';
    vectorAlert.textContent = `文件大小不符合要求：${size} 字节（必须为 8 ~ 491,520 字节）。`;
    updateSendButton();
    return;
  }

  fileSizeValid = true;
  const bytes = new Uint8Array(await selectedFile.arrayBuffer());
  const crc = crc32Bytes(bytes).toString(16).toUpperCase().padStart(8, '0');
  const msp = readU32LE(bytes, 0);
  const reset = readU32LE(bytes, 4);
  const resetAddr = (reset & ~1) >>> 0;

  $('#metaCrc').textContent = crc;
  $('#metaMsp').textContent = formatHex32(msp);
  $('#metaReset').textContent = formatHex32(reset);

  const mspOk = msp > 0x20000000 && msp <= 0x20010000 && (msp & 7) === 0;
  const thumbOk = (reset & 1) === 1;
  const addrOk = resetAddr >= 0x08008000 && resetAddr < 0x08080000;

  if (mspOk && thumbOk && addrOk) {
    fileCheckOk = true;
    vectorAlert.className = 'alert ok';
    vectorAlert.textContent = `向量表校验通过：MSP 与 Reset_Handler 均符合 STM32F103ZE App 分区 (0x08008000) 要求。`;
  } else {
    fileCheckOk = false;
    vectorAlert.className = 'alert warn';
    if (resetAddr >= 0x08000000 && resetAddr < 0x08008000) {
      vectorAlert.textContent = `警告：检测到复位向量 ${formatHex32(reset)} 位于 Bootloader 区 (0x08000000)！请确认选择的是链接在 0x08008000 的 App BIN，否则 Bootloader 校验将拒绝启动。`;
    } else {
      vectorAlert.textContent = `警告：Cortex-M3 向量表校验未通过 (MSP=${formatHex32(msp)}, Reset=${formatHex32(reset)})，该文件可能不是有效的 App BIN。`;
    }
    overrideRow.style.display = 'flex';
  }
  updateSendButton();
}

dropzone.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', () => inspectSelectedFile(fileInput.files[0]));
dropzone.addEventListener('dragover', e => { e.preventDefault(); dropzone.classList.add('dragover'); });
dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
dropzone.addEventListener('drop', e => {
  e.preventDefault();
  dropzone.classList.remove('dragover');
  if (e.dataTransfer.files && e.dataTransfer.files.length) {
    inspectSelectedFile(e.dataTransfer.files[0]);
  }
});

async function refreshPorts() {
  try {
    const resp = await fetch('/api/ports');
    const data = await resp.json();
    serialPort.innerHTML = '';
    sniffPort.innerHTML = '<option value="">选择辅助串口…</option>';
    if (!data.ports || !data.ports.length) {
      serialPort.innerHTML = '<option value="">未检测到可用串口</option>';
    } else {
      for (const item of data.ports) {
        const opt1 = document.createElement('option');
        opt1.value = item.device;
        opt1.textContent = `${item.device} — ${item.description}`;
        serialPort.appendChild(opt1);

        const opt2 = document.createElement('option');
        opt2.value = item.device;
        opt2.textContent = `${item.device} (${item.description})`;
        sniffPort.appendChild(opt2);
      }
    }
  } catch (err) {
    serialPort.innerHTML = '<option value="">串口列表读取失败</option>';
  }
  updateSendButton();
}
$('#btnRefreshPorts').addEventListener('click', refreshPorts);

$('#btnPing').addEventListener('click', async () => {
  const host = wifiHost.value.trim();
  const port = parseInt(wifiPort.value, 10) || 5000;
  if (!host) {
    addLog('请先输入 ESP8266 的 IP 地址。');
    return;
  }
  savePrefs();
  const btn = $('#btnPing');
  btn.disabled = true;
  btn.textContent = '连接中…';
  try {
    const resp = await fetch(`/api/ping?host=${encodeURIComponent(host)}&port=${port}`, { method: 'POST' });
    const data = await resp.json();
    if (data.ok) {
      addLog(`TCP 连通性测试成功：${host}:${port} 响应正常 (${data.rtt_ms} ms)`);
      statusText.textContent = `ESP8266 在线 (${host}:${port}，延迟 ${data.rtt_ms} ms)`;
      statusText.className = 'ok';
    } else {
      addLog(`TCP 连接失败 (${host}:${port})：${data.message}`);
      statusText.textContent = `无法连接到 ${host}:${port}：${data.message}`;
      statusText.className = 'err';
    }
  } catch (err) {
    addLog(`测试请求异常：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = '测试连接';
  }
});

$('#btnScan').addEventListener('click', async () => {
  const port = parseInt(wifiPort.value, 10) || 5000;
  const hint = wifiHost.value.trim();
  const btn = $('#btnScan');
  btn.disabled = true;
  btn.textContent = '扫描中…';
  $('#scanResultRow').style.display = 'block';
  $('#scanSummary').textContent = `正在扫描局域网内开放 TCP ${port} 端口的设备…`;
  $('#scanChips').innerHTML = '';
  try {
    const resp = await fetch(`/api/scan?port=${port}&hint=${encodeURIComponent(hint)}`, { method: 'POST' });
    const data = await resp.json();
    if (data.error) {
      $('#scanSummary').textContent = data.error;
      addLog(`局域网扫描提示：${data.error}`);
      return;
    }
    const prefixes = (data.scanned_prefixes || []).join(', ');
    if (!data.devices.length) {
      $('#scanSummary').textContent = `已扫描网段 ${prefixes}，未发现开放端口 ${port} 的设备（请确认开发板已上电并连入同一 2.4GHz Wi-Fi）。`;
      addLog(`扫描完成 (${prefixes})：未发现开放端口 ${port} 的设备。`);
    } else {
      $('#scanSummary').textContent = `在网段 ${prefixes} 发现 ${data.devices.length} 台设备（点击自动填入）：`;
      for (const dev of data.devices) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'scan-chip';
        chip.textContent = `${dev.ip}:${dev.port} (${dev.rtt_ms} ms)`;
        chip.addEventListener('click', () => {
          wifiHost.value = dev.ip;
          wifiPort.value = dev.port;
          savePrefs();
          updateSendButton();
          addLog(`已选择设备 ${dev.ip}:${dev.port}`);
        });
        $('#scanChips').appendChild(chip);
      }
      if (data.devices.length === 1) {
        wifiHost.value = data.devices[0].ip;
        savePrefs();
        updateSendButton();
        addLog(`已自动填入发现的唯一设备：${data.devices[0].ip}:${port}`);
      }
    }
  } catch (err) {
    $('#scanSummary').textContent = `扫描失败：${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = '局域网扫描设备';
  }
});

$('#btnSniffIp').addEventListener('click', async () => {
  const portName = sniffPort.value;
  if (!portName) {
    addLog('请先在下拉框中选择连接了 USART1 (PA9/PA10) 的串口，再点击“从串口捕获 IP”。');
    return;
  }
  const btn = $('#btnSniffIp');
  btn.disabled = true;
  btn.textContent = '请按开发板复位键…';
  addLog(`正在监听 ${portName} (最长 25 秒)，请按一下开发板 RESET 复位键以打印 Wi-Fi IP…`);
  try {
    const resp = await fetch(`/api/sniff_ip?port=${encodeURIComponent(portName)}`, { method: 'POST' });
    const data = await resp.json();
    if (data.logs && data.logs.length) {
      for (const line of data.logs) addLog(`[USART1] ${line}`);
    }
    if (data.ip) {
      wifiHost.value = data.ip;
      savePrefs();
      updateSendButton();
      addLog(`成功从串口捕获 ESP8266 IP：${data.ip}`);
      statusText.textContent = `已捕获 ESP8266 IP：${data.ip}`;
      statusText.className = 'ok';
    } else {
      addLog(data.error || '未在串口输出中检测到有效 IP 地址。');
    }
  } catch (err) {
    addLog(`串口捕获失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = '从串口捕获 IP';
  }
});

btnSend.addEventListener('click', async () => {
  if (!selectedFile) return;
  savePrefs();
  resetStageBar();
  statusText.className = '';
  btnSend.disabled = true;
  btnCancel.style.display = '';

  const params = new URLSearchParams({ mode });
  if (mode === 'wifi') {
    params.set('host', wifiHost.value.trim());
    params.set('port', String(parseInt(wifiPort.value, 10) || 5000));
    params.set('profile', wifiProfile.value);
  } else {
    params.set('serial_port', serialPort.value);
  }
  if (forceUpload.checked) params.set('force', '1');

  try {
    const resp = await fetch(`/api/upload?${params.toString()}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: selectedFile,
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || '启动升级任务失败');
    addLog(`启动升级：${selectedFile.name} (${data.length} 字节，CRC32=${data.crc32})`);
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 250);
  } catch (err) {
    statusText.textContent = `启动失败：${err.message}`;
    statusText.className = 'err';
    btnCancel.style.display = 'none';
    updateSendButton();
  }
});

btnCancel.addEventListener('click', async () => {
  try {
    await fetch('/api/cancel', { method: 'POST' });
  } catch (_) {}
});

function formatEta(seconds) {
  if (!seconds || seconds <= 0 || !isFinite(seconds)) return '';
  if (seconds < 60) return ` · 剩余约 ${Math.ceil(seconds)}s`;
  const m = Math.floor(seconds / 60), s = Math.ceil(seconds % 60);
  return ` · 剩余约 ${m}m${s}s`;
}

async function pollStatus() {
  try {
    const resp = await fetch('/api/status');
    const data = await resp.json();
    statusText.textContent = data.status;
    progressFill.style.width = `${data.progress.toFixed(1)}%`;
    renderStageBar(data.stage || 1, data.finished, data.success);

    const speedPart = data.speed_kbps > 0 ? ` · ${data.speed_kbps.toFixed(1)} KB/s` : '';
    const etaPart = data.running ? formatEta(data.eta_seconds) : '';
    metricsText.textContent = `${data.progress.toFixed(1)}% · ${data.sent_bytes.toLocaleString()} / ${data.total_bytes.toLocaleString()} 字节${speedPart}${etaPart}`;

    if (data.new_logs && data.new_logs.length) {
      for (const line of data.new_logs) addLog(line);
    }
    if (data.finished) {
      clearInterval(pollTimer);
      pollTimer = null;
      btnCancel.style.display = 'none';
      statusText.className = data.success ? 'ok' : 'err';
      updateSendButton();
    }
  } catch (err) {
    statusText.textContent = `读取进度失败：${err.message}`;
    statusText.className = 'err';
  }
}

refreshPorts();
</script>
</body>
</html>
'''


class OtaService:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.running = False
        self.finished = False
        self.success = False
        self.stage = 0
        self.status = "请选择固件文件并配置目标设备。"
        self.progress = 0.0
        self.sent_bytes = 0
        self.total_bytes = 0
        self.speed_kbps = 0.0
        self.eta_seconds = 0.0
        self.logs: list[str] = []
        self.log_cursor = 0

    def log(self, message: str) -> None:
        with self.lock:
            self.logs.append(message)
            if len(self.logs) > 400:
                overflow = len(self.logs) - 400
                self.logs = self.logs[-400:]
                self.log_cursor = max(0, self.log_cursor - overflow)

    def set_state(self, *, status: str | None = None, stage: int | None = None) -> None:
        with self.lock:
            if status is not None:
                self.status = status
            if stage is not None:
                self.stage = stage

    def cancel(self) -> None:
        self.cancel_event.set()

    def snapshot(self) -> dict:
        with self.lock:
            new_logs = self.logs[self.log_cursor :]
            self.log_cursor = len(self.logs)
            return {
                "running": self.running,
                "finished": self.finished,
                "success": self.success,
                "stage": self.stage,
                "status": self.status,
                "progress": self.progress,
                "sent_bytes": self.sent_bytes,
                "total_bytes": self.total_bytes,
                "speed_kbps": self.speed_kbps,
                "eta_seconds": self.eta_seconds,
                "new_logs": new_logs,
            }

    def begin_wifi_upload(
        self, host: str, port: int, profile_key: str, image: bytes, force: bool = False
    ) -> tuple[bool, str, int]:
        check = inspect_firmware(image)
        if not check["size_valid"]:
            return False, check["warning"] or "固件长度无效", 0
        if not check["vector_valid"] and not force:
            return False, f"固件向量表校验未通过：{check['warning']}", 0

        with self.lock:
            if self.running:
                return False, "已有升级任务正在进行中。", 0
            self._reset_job_locked(len(image), f"正在连接 ESP8266 ({host}:{port})……")

        worker = threading.Thread(
            target=self._wifi_worker,
            args=(host, port, profile_key, image, check["crc32_int"]),
            daemon=True,
        )
        worker.start()
        return True, check["crc32"], len(image)

    def begin_serial_upload(
        self, port_name: str, image: bytes, force: bool = False
    ) -> tuple[bool, str, int]:
        check = inspect_firmware(image)
        if not check["size_valid"]:
            return False, check["warning"] or "固件长度无效", 0
        if not check["vector_valid"] and not force:
            return False, f"固件向量表校验未通过：{check['warning']}", 0

        with self.lock:
            if self.running:
                return False, "已有升级任务正在进行中。", 0
            self._reset_job_locked(len(image), f"正在打开串口 {port_name}……")

        worker = threading.Thread(
            target=self._serial_worker,
            args=(port_name, image, check["crc32_int"]),
            daemon=True,
        )
        worker.start()
        return True, check["crc32"], len(image)

    def _reset_job_locked(self, total_bytes: int, initial_status: str) -> None:
        self.cancel_event.clear()
        self.running = True
        self.finished = False
        self.success = False
        self.stage = 1
        self.progress = 0.0
        self.sent_bytes = 0
        self.total_bytes = total_bytes
        self.speed_kbps = 0.0
        self.eta_seconds = 0.0
        self.status = initial_status
        self.logs.clear()
        self.log_cursor = 0

    def _wifi_worker(
        self, host: str, port: int, profile_key: str, image: bytes, image_crc: int
    ) -> None:
        transport: _TcpTransport | None = None
        chunk_size, target_interval, profile_desc = WIFI_PROFILES.get(
            profile_key, WIFI_PROFILES["stable"]
        )
        try:
            self.log(f"正在建立 TCP 连接 → {host}:{port}（速率档位：{profile_desc}）")
            transport = _TcpTransport(host, port, timeout=CONNECT_TIMEOUT_SECONDS)
            # 留出 100ms 让 ESP8266 先向 STM32 输出完 "0,CONNECT\r\n"
            time.sleep(0.10)
            self.log(f"已连接 ESP8266 TCP Server ({host}:{port})。")

            self._execute_ota_transfer(
                transport=transport,
                image=image,
                image_crc=image_crc,
                chunk_size=chunk_size,
                chunk_interval=target_interval,
                channel_label="Wi-Fi TCP",
            )
        except InterruptedError as exc:
            self.log(f"已取消：{exc}")
            self.set_state(
                status="传输已取消。若 MCU 已回复 READY 进入接收态，再次升级前请按开发板复位键（原固件不受影响）。"
            )
        except Exception as exc:
            self.log(f"错误：{exc}")
            self.set_state(status=f"无线升级失败：{exc}")
        finally:
            if transport is not None:
                transport.close()
            with self.lock:
                self.running = False
                self.finished = True
                self.speed_kbps = 0.0
                self.eta_seconds = 0.0

    def _serial_worker(self, port_name: str, image: bytes, image_crc: int) -> None:
        transport: _SerialTransport | None = None
        try:
            self.log(f"正在打开串口 {port_name}（{BAUD_RATE} 8N1）")
            transport = _SerialTransport(port_name, BAUD_RATE)
            # 部分 USB-TTL 打开串口时 DTR/RTS 可能触发复位，等待启动完成
            time.sleep(1.0)
            transport.reset_input()
            self.log(f"串口 {port_name} 已就绪。")

            self._execute_ota_transfer(
                transport=transport,
                image=image,
                image_crc=image_crc,
                chunk_size=SERIAL_CHUNK_SIZE,
                chunk_interval=0.0,
                channel_label="USART1",
            )
        except InterruptedError as exc:
            self.log(f"已取消：{exc}")
            self.set_state(status="串口传输已取消。若 MCU 已开始接收，请复位开发板后重试。")
        except Exception as exc:
            self.log(f"错误：{exc}")
            self.set_state(status=f"串口升级失败：{exc}")
        finally:
            if transport is not None:
                transport.close()
            with self.lock:
                self.running = False
                self.finished = True
                self.speed_kbps = 0.0
                self.eta_seconds = 0.0

    def _execute_ota_transfer(
        self,
        *,
        transport: _TcpTransport | _SerialTransport,
        image: bytes,
        image_crc: int,
        chunk_size: int,
        chunk_interval: float,
        channel_label: str,
    ) -> None:
        if self.cancel_event.is_set():
            raise InterruptedError("用户已取消升级任务。")

        # 阶段 2: 发送 13 字节 START 帧头
        self.set_state(stage=2, status="正在发送 13 字节 START 帧头（长度 + CRC32）……")
        header = b"START" + struct.pack("<II", len(image), image_crc)
        transport.write_all(header)
        if isinstance(transport, _SerialTransport):
            transport.flush()
        self.log(
            f"PC → MCU [{channel_label}]：START | 长度={len(image)} 字节 | CRC32=0x{image_crc:08X}"
        )

        # 阶段 3: 等待 MCU 记录 EEPROM 并擦除 W25Q64 后回复 READY
        self.set_state(stage=3, status="等待 MCU 准备 EEPROM 与擦除 W25Q64 暂存区……")
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        got_ready = False
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            line = transport.read_line(min(1.0, remaining), self.cancel_event)
            if line is None:
                continue
            self.log(f"MCU → PC：{line}")
            if line.startswith("ERR"):
                raise RuntimeError(f"MCU 返回错误：{explain_mcu_error(line)}")
            if line == "BUSY,EEPROM":
                self.set_state(stage=3, status="MCU 正在写入 AT24C02 接收状态标记……")
            elif line == "BUSY,ERASE":
                sectors = (len(image) + 4095) // 4096
                self.set_state(
                    stage=3,
                    status=f"MCU 正在擦除 W25Q64 外部 Flash（共 {sectors} 个 4KB 扇区），请稍候……",
                )
            elif line == "READY":
                got_ready = True
                break

        if not got_ready:
            raise TimeoutError(
                f"等待 MCU 回复 READY 超时 ({int(READY_TIMEOUT_SECONDS)}s)，请检查开发板是否处于运行态。"
            )

        # 阶段 4: 流式发送原始 BIN 数据
        self.log("MCU 已回复 READY，开始流式传输 BIN 固件数据……")
        self.set_state(stage=4, status="正在传输 BIN 固件数据……")
        total = len(image)
        sent = 0
        start_stream_t = time.perf_counter()

        while sent < total:
            if self.cancel_event.is_set():
                raise InterruptedError("用户已取消升级任务。")

            # 非阻塞检查 MCU 是否提前发回了 ERR,* 中止消息
            for early_line in transport.poll_lines():
                self.log(f"MCU → PC：{early_line}")
                if early_line.startswith("ERR"):
                    raise RuntimeError(f"传输途中 MCU 报错中止：{explain_mcu_error(early_line)}")

            chunk_t0 = time.perf_counter()
            end = min(sent + chunk_size, total)
            transport.write_all(memoryview(image)[sent:end])
            sent = end

            elapsed = max(1e-3, time.perf_counter() - start_stream_t)
            kbps = (sent / 1024.0) / elapsed
            eta = ((total - sent) / 1024.0) / kbps if kbps > 0 else 0.0
            with self.lock:
                self.sent_bytes = sent
                self.progress = sent * 100.0 / total
                self.speed_kbps = round(kbps, 2)
                self.eta_seconds = round(eta, 1)

            if chunk_interval > 0.0 and sent < total:
                spent = time.perf_counter() - chunk_t0
                sleep_time = chunk_interval - spent
                if sleep_time > 0.001:
                    time.sleep(sleep_time)

        if isinstance(transport, _SerialTransport):
            transport.flush()

        total_stream_s = max(1e-3, time.perf_counter() - start_stream_t)
        avg_kbps = (total / 1024.0) / total_stream_s
        self.log(
            f"BIN 数据发送完毕（共 {total} 字节，耗时 {total_stream_s:.2f}s，平均速率 {avg_kbps:.2f} KB/s）。"
        )

        # 阶段 5: 等待 MCU 完成末尾页刷写、CRC32 校验、EEPROM 提交并回复 DONE
        self.set_state(stage=5, status="数据已发完，正在等待 MCU 校验 CRC32 并提交升级标记……")
        done_deadline = time.monotonic() + DONE_TIMEOUT_SECONDS
        got_done = False
        while time.monotonic() < done_deadline:
            remaining = max(0.1, done_deadline - time.monotonic())
            line = transport.read_line(min(1.0, remaining), self.cancel_event)
            if line is None:
                continue
            self.log(f"MCU → PC：{line}")
            if line.startswith("ERR"):
                raise RuntimeError(f"MCU 校验/提交失败：{explain_mcu_error(line)}")
            if line == "DONE":
                got_done = True
                break

        if not got_done:
            raise TimeoutError(
                f"等待 MCU 回复 DONE 超时 ({int(DONE_TIMEOUT_SECONDS)}s)，可能有字节在无线链路丢失，请复位开发板并选用“稳定推荐”或“弱网兼容”模式重试。"
            )

        with self.lock:
            self.success = True
            self.progress = 100.0
            self.sent_bytes = total
            self.stage = 5
            self.status = "OTA 升级包传输成功！MCU 已校验通过并自动复位，Bootloader 正在刷入新固件。"
        self.log("升级成功：MCU 已回复 DONE 并触发 NVIC_SystemReset() 自动重启安装新固件！")


def sniff_esp8266_ip_from_serial(port_name: str, timeout_s: float = 25.0) -> dict:
    """从 USART1 监听 ESP8266 初始化打印的 +CIFSR:STAIP,\"x.x.x.x\" 信息."""
    if serial is None:
        return {"ip": None, "logs": [], "error": "未安装 pyserial，无法打开串口监听。"}

    ip_pattern = re.compile(r'STAIP,"(\d{1,3}(?:\.\d{1,3}){3})"')
    fallback_pattern = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
    captured_logs: list[str] = []
    detected_ip: str | None = None

    try:
        with serial.Serial(port=port_name, baudrate=BAUD_RATE, timeout=0.25) as dev:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                raw = dev.readline()
                if not raw:
                    continue
                line = raw.decode("ascii", errors="replace").strip()
                if not line:
                    continue
                captured_logs.append(line)
                m = ip_pattern.search(line)
                if m and m.group(1) != "0.0.0.0":
                    detected_ip = m.group(1)
                    break
                if "CIFSR" in line:
                    m2 = fallback_pattern.search(line)
                    if m2 and m2.group(1) != "0.0.0.0":
                        detected_ip = m2.group(1)
                        break
    except Exception as exc:
        return {"ip": None, "logs": captured_logs, "error": f"打开或读取串口失败：{exc}"}

    if detected_ip:
        return {"ip": detected_ip, "logs": captured_logs, "error": ""}
    return {
        "ip": None,
        "logs": captured_logs,
        "error": "监听超时，未捕获到 +CIFSR:STAIP 输出（请确认连接的是 PA9/USART1 TX 且监听期间按下了复位键）。",
    }


SERVICE = OtaService()


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "STM32Esp8266Ota/2.0"

    def log_message(self, format_string: str, *args) -> None:
        return

    def _send_json(self, status_code: int, payload: dict) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            content = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        elif parsed.path == "/api/ports":
            if list_ports is None:
                self._send_json(200, {"ports": [], "serial_available": False})
                return
            ports = [
                {"device": item.device, "description": item.description}
                for item in list_ports.comports()
            ]
            self._send_json(200, {"ports": ports, "serial_available": True})
        elif parsed.path == "/api/status":
            self._send_json(200, SERVICE.snapshot())
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path == "/api/ping":
            host = query.get("host", [""])[0].strip()
            try:
                port = int(query.get("port", [str(DEFAULT_WIFI_PORT)])[0])
            except ValueError:
                self._send_json(400, {"ok": False, "message": "端口号无效"})
                return
            if not host or not (1 <= port <= 65535):
                self._send_json(400, {"ok": False, "message": "请输入有效的 IP 与端口"})
                return
            ok, rtt_ms, msg = tcp_ping_host(host, port, timeout=2.0)
            self._send_json(200, {"ok": ok, "rtt_ms": rtt_ms, "message": msg})
            return

        if parsed.path == "/api/scan":
            try:
                port = int(query.get("port", [str(DEFAULT_WIFI_PORT)])[0])
            except ValueError:
                port = DEFAULT_WIFI_PORT
            hint = query.get("hint", [""])[0]
            result = scan_lan_for_esp8266(port=port, subnet_hint=hint)
            self._send_json(200, result)
            return

        if parsed.path == "/api/sniff_ip":
            if SERVICE.running:
                self._send_json(409, {"error": "升级任务正在进行中，无法占用串口。"})
                return
            port_name = query.get("port", [""])[0].strip()
            if not port_name:
                self._send_json(400, {"error": "未指定串口。"})
                return
            result = sniff_esp8266_ip_from_serial(port_name)
            self._send_json(200, result)
            return

        if parsed.path == "/api/cancel":
            SERVICE.cancel()
            self._send_json(200, {"ok": True})
            return

        if parsed.path == "/api/upload":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "无效的文件长度。"})
                return
            if length <= 0 or length > HTTP_BODY_LIMIT:
                self._send_json(400, {"error": f"BIN 大小必须在 1..{HTTP_BODY_LIMIT} 字节范围内。"})
                return

            image = self.rfile.read(length)
            if len(image) != length:
                self._send_json(400, {"error": "BIN 文件读取不完整。"})
                return

            mode = query.get("mode", ["wifi"])[0]
            force = query.get("force", ["0"])[0] == "1"

            if mode == "wifi":
                host = query.get("host", [""])[0].strip()
                try:
                    port = int(query.get("port", [str(DEFAULT_WIFI_PORT)])[0])
                except ValueError:
                    self._send_json(400, {"error": "TCP 端口号无效。"})
                    return
                if not host or not (1 <= port <= 65535):
                    self._send_json(400, {"error": "请先填写有效的 ESP8266 IP 地址和端口号。"})
                    return
                profile = query.get("profile", ["stable"])[0]
                accepted, msg, img_len = SERVICE.begin_wifi_upload(
                    host, port, profile, image, force=force
                )
            elif mode == "serial":
                serial_port = query.get("serial_port", [""])[0].strip()
                if not serial_port:
                    self._send_json(400, {"error": "请先选择串口。"})
                    return
                accepted, msg, img_len = SERVICE.begin_serial_upload(
                    serial_port, image, force=force
                )
            else:
                self._send_json(400, {"error": f"不支持的传输模式：{mode}"})
                return

            if not accepted:
                self._send_json(400, {"error": msg})
                return
            self._send_json(202, {"length": img_len, "crc32": msg})
            return

        self._send_json(404, {"error": "Not found"})


def run_cli(args: argparse.Namespace) -> int:
    """命令行模式：支持脚本化无线/串口烧录或局域网扫描."""
    if args.scan:
        print(f"正在扫描局域网内开放 TCP {args.port} 端口的设备...")
        res = scan_lan_for_esp8266(port=args.port)
        if res.get("error"):
            print("扫描失败：", res["error"])
            return 1
        print("已扫描网段：", ", ".join(res["scanned_prefixes"]))
        if not res["devices"]:
            print("未发现开放该端口的设备。")
            return 1
        for dev in res["devices"]:
            print(f"  发现设备 -> {dev['ip']}:{dev['port']}  ({dev['rtt_ms']} ms)")
        return 0

    if not args.bin:
        print("错误：命令行发送模式需指定 .bin 文件路径。", file=sys.stderr)
        return 2

    bin_path = pathlib.Path(args.bin)
    if not bin_path.is_file():
        print(f"错误：找不到固件文件 {bin_path}", file=sys.stderr)
        return 2

    image = bin_path.read_bytes()
    info = inspect_firmware(image)
    print(
        f"固件信息: {bin_path.name} | {info['size']} 字节 | CRC32={info['crc32']} | "
        f"MSP={info['msp']} | Reset={info['reset_handler']}"
    )
    if not info["size_valid"]:
        print(f"错误：{info['warning']}", file=sys.stderr)
        return 2
    if not info["vector_valid"] and not args.force:
        print(f"错误：{info['warning']}\n（如确认无误可添加 --force 强制发送）", file=sys.stderr)
        return 2

    if args.wifi:
        host = args.wifi
        port = args.port
        if ":" in host:
            h_part, p_part = host.rsplit(":", 1)
            host, port = h_part, int(p_part)
        ok, msg, _ = SERVICE.begin_wifi_upload(host, port, args.profile, image, force=args.force)
    else:
        ok, msg, _ = SERVICE.begin_serial_upload(args.serial, image, force=args.force)

    if not ok:
        print(f"启动失败：{msg}", file=sys.stderr)
        return 1

    last_pct = -1
    while True:
        snap = SERVICE.snapshot()
        for line in snap["new_logs"]:
            print(f"  {line}")
        pct = int(snap["progress"] // 10) * 10
        if snap["stage"] == 4 and pct > last_pct:
            last_pct = pct
            print(
                f"  进度: {snap['progress']:5.1f}% ({snap['sent_bytes']}/{snap['total_bytes']} B, "
                f"{snap['speed_kbps']:.1f} KB/s)"
            )
        if snap["finished"]:
            return 0 if snap["success"] else 1
        time.sleep(0.2)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="STM32 + ESP8266 Wi-Fi (TCP) / UART App OTA 上位机工具"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--wifi", metavar="IP[:PORT]", help="通过命令行向指定 ESP8266 IP 无线发送 BIN")
    group.add_argument("--serial", metavar="COMx", help="通过命令行向指定串口发送 BIN")
    group.add_argument("--scan", action="store_true", help="扫描局域网内开放 OTA TCP 端口的设备")
    parser.add_argument("bin", nargs="?", help="待发送的 App .bin 固件文件路径（命令行模式使用）")
    parser.add_argument("--port", type=int, default=DEFAULT_WIFI_PORT, help=f"ESP8266 TCP 端口（默认 {DEFAULT_WIFI_PORT}）")
    parser.add_argument(
        "--profile",
        choices=list(WIFI_PROFILES.keys()),
        default="stable",
        help="Wi-Fi 发送速率模式（默认 stable）",
    )
    parser.add_argument("--force", action="store_true", help="忽略 Cortex-M3 向量表地址检查强制发送")
    parser.add_argument("--http-port", type=int, default=0, help="本地 Web 界面监听端口（默认自动分配）")
    parser.add_argument("--no-browser", action="store_true", help="启动 Web 服务但不自动弹出浏览器")
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.wifi or args.serial or args.scan:
        raise SystemExit(run_cli(args))

    server = ThreadingHTTPServer(("127.0.0.1", args.http_port), RequestHandler)
    url = f"http://127.0.0.1:{server.server_port}/"
    print("=" * 58)
    print("  STM32 + ESP8266 Wi-Fi / 串口双模 OTA 上位机已启动")
    print(f"  浏览器访问地址: {url}")
    print("  关闭此窗口或按 Ctrl+C 即可停止上位机服务。")
    print("=" * 58)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n上位机已退出。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
