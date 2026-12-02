"""STM32 全通道自动烧录脚本 (支持有线调试器 SWD + ESP8266 无线 Wi-Fi OTA / 串口 OTA).

已绑定本机烧录与编译工具路径:
- Keil uVision CLI (CMSIS-DAP 等) : E:\\ewadf\\UV4\\UV4.exe
- STM32CubeProgrammer CLI         : F:\\cubepro\\bin\\STM32_Programmer_CLI.exe
- STM32 ST-LINK Utility CLI       : D:\\soft\\stlink\\ST-LINK Utility\\ST-LINK_CLI.exe
- ESP8266 Wi-Fi / 串口 OTA 引擎    : tools/ota_sender.py

常用命令示例 (非常适合远程 SSH / 自动化流水线):
  py flash.py -b                           # 编译 App 并自动选择可用通道烧录 (优先已连调试器, 否则自动扫描局域网 ESP8266 无线烧录)
  py flash.py -b --wifi 192.168.1.105      # 增量编译 App 并通过指定 ESP8266 IP 无线 OTA 烧录
  py flash.py -b --wifi 192.168.1.105 --save  # 编译并无线烧录，同时保存默认 IP 供后续直接 py flash.py -b 使用
  py flash.py -r --wifi auto               # 全量重编译 App 并自动扫描局域网内的 ESP8266 无线烧录
  py flash.py -b --serial COM5             # 编译 App 并通过 USART1 串口 OTA 烧录
  py flash.py bootloader -b                # 编译并通过有线调试器 (CMSIS-DAP / ST-Link) 烧录 Bootloader
  py flash.py all -b                       # 一键编译并烧录 Bootloader + App
  py flash.py --check                      # 自检本机所有烧录工具、USB 调试器、串口与局域网 ESP8266 状态
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

import build as build_mod

WORKSPACE_ROOT = pathlib.Path(__file__).resolve().parent
OTA_TOOLS_DIR = WORKSPACE_ROOT / "tools"
if str(OTA_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(OTA_TOOLS_DIR))

import ota_sender  # noqa: E402

CONFIG_FILE = WORKSPACE_ROOT / ".flash_config.json"

CANDIDATE_CUBEPROG_PATHS = [
    pathlib.Path(r"F:\cubepro\bin\STM32_Programmer_CLI.exe"),
    pathlib.Path(r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe"),
    pathlib.Path(r"C:\Program Files (x86)\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe"),
]

CANDIDATE_STLINK_PATHS = [
    pathlib.Path(r"D:\soft\stlink\ST-LINK Utility\ST-LINK_CLI.exe"),
    pathlib.Path(r"C:\Program Files (x86)\STMicroelectronics\STM32 ST-LINK Utility\ST-LINK Utility\ST-LINK_CLI.exe"),
]


def load_saved_config() -> dict:
    if CONFIG_FILE.is_file():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def find_cubeprog_exe() -> pathlib.Path | None:
    env_val = os.environ.get("STM32_PROGRAMMER_CLI", "").strip()
    if env_val and pathlib.Path(env_val).is_file():
        return pathlib.Path(env_val)
    for p in CANDIDATE_CUBEPROG_PATHS:
        if p.is_file():
            return p
    hit = shutil.which("STM32_Programmer_CLI.exe") or shutil.which("STM32_Programmer_CLI")
    return pathlib.Path(hit) if hit else None


def find_stlink_exe() -> pathlib.Path | None:
    env_val = os.environ.get("STLINK_CLI", "").strip()
    if env_val and pathlib.Path(env_val).is_file():
        return pathlib.Path(env_val)
    for p in CANDIDATE_STLINK_PATHS:
        if p.is_file():
            return p
    hit = shutil.which("ST-LINK_CLI.exe") or shutil.which("ST-LINK_CLI")
    return pathlib.Path(hit) if hit else None


def detect_usb_debug_probes() -> dict[str, list[str]]:
    """通过 Windows PnP 快速枚举当前已插入的硬件调试器，避免无硬件时 UV4 弹窗阻塞远程脚本."""
    probes: dict[str, list[str]] = {"cmsis_dap": [], "stlink": [], "jlink": []}
    ps_cmd = (
        "Get-PnpDevice -PresentOnly | "
        "Where-Object { $_.InstanceId -match '^(USB|HID)\\\\' } | "
        "ForEach-Object { \"$($_.FriendlyName)|$($_.InstanceId)\" }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=6,
        )
    except Exception:
        return probes

    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        # ST-Link VID 0483 & PID 3748/374B/374E/374F/3752/3753
        if "ST-LINK" in upper or "STLINK" in upper or re.search(
            r"VID_0483&PID_37(48|4B|4E|4F|52|53)", upper
        ):
            probes["stlink"].append(line)
        # J-Link VID 1366
        elif "J-LINK" in upper or "JLINK" in upper or "VID_1366" in upper:
            probes["jlink"].append(line)
        # CMSIS-DAP (Arm mbed 0D28, Keil C251, 野火 Fire-DAP FAED, 正点原子/沁恒等)
        elif any(
            tag in upper
            for tag in ("CMSIS-DAP", "CMSIS_DAP", "DAPLINK", "DAP-LINK", "FIRE-DAP", "VID_0D28", "VID_C251", "VID_FAED")
        ):
            probes["cmsis_dap"].append(line)

    return probes


def flash_via_keil(
    spec: build_mod.ProjectSpec,
    *,
    force_probe: bool = False,
    timeout_seconds: int = 90,
) -> bool:
    """使用 Keil UV4.exe -j0 -f 调用工程配置的调试器 (如 CMSIS-DAP) 进行扇区烧录."""
    uv4_exe = build_mod.find_uv4_exe()
    if not spec.axf_path.is_file():
        print(f"[错误] 未找到可执行镜像 {spec.axf_path}，请先运行 build.py 或附加 -b 参数编译。", file=sys.stderr)
        return False

    if not force_probe:
        probes = detect_usb_debug_probes()
        if not (probes["cmsis_dap"] or probes["stlink"] or probes["jlink"]):
            print(
                "[错误] 未检测到已插入的 CMSIS-DAP / ST-Link / J-Link 调试器。\n"
                "       (若使用的是自定义 VID 的调试器，可附加 --force-probe 跳过 USB 预检)",
                file=sys.stderr,
            )
            return False

    log_path = spec.uvprojx.parent / f".uv4_{spec.target_name}_flash.log"
    if log_path.exists():
        log_path.unlink()

    print(f"[Keil 烧录] 正在通过 {uv4_exe.name} 烧录 {spec.target_name} ({spec.axf_path.name})...")
    cmd = [
        str(uv4_exe),
        "-j0",
        "-f",
        str(spec.uvprojx),
        "-t",
        spec.target_name,
        "-o",
        str(log_path),
    ]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(cmd, cwd=str(spec.uvprojx.parent), timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        print(
            f"[超时] Keil UV4 烧录超过 {timeout_seconds}s 未响应，请检查调试器连接与供电。",
            file=sys.stderr,
        )
        return False
    elapsed = time.perf_counter() - t0

    log_text = build_mod.read_text_auto_encoding(log_path) if log_path.is_file() else ""
    if log_path.is_file():
        try:
            log_path.unlink()
        except OSError:
            pass

    if log_text.strip():
        for line in log_text.strip().splitlines():
            print(f"  {line}")

    lower_log = log_text.lower()
    failed_keywords = ("error:", "flash download failed", "no cortex-m", "cannot load flash", "target dll has been cancelled")
    if proc.returncode != 0 or any(k in lower_log for k in failed_keywords):
        print(f"[烧录失败] Keil UV4 返回码={proc.returncode} (耗时 {elapsed:.2f}s)", file=sys.stderr)
        return False

    print(f"[烧录成功] Keil 调试器已完成烧录校验 (耗时 {elapsed:.2f}s)")
    return True


def flash_via_cubeprog(
    spec: build_mod.ProjectSpec,
    *,
    bin_override: pathlib.Path | None = None,
    port: str = "SWD",
) -> bool:
    """使用 STM32CubeProgrammer CLI 烧录 (支持 ST-Link SWD / USB DFU / 串口 ISP)."""
    cli = find_cubeprog_exe()
    if cli is None:
        print("[错误] 未找到 STM32_Programmer_CLI.exe。", file=sys.stderr)
        return False

    if bin_override is not None:
        image_path = bin_override.resolve()
        write_args = ["-w", str(image_path), f"0x{spec.flash_base:08X}"]
    elif spec.hex_path.is_file() and (
        not spec.bin_path.is_file()
        or spec.hex_path.stat().st_mtime >= spec.bin_path.stat().st_mtime - 1.0
    ):
        image_path = spec.hex_path
        write_args = ["-w", str(image_path)]
    elif spec.bin_path.is_file():
        image_path = spec.bin_path
        write_args = ["-w", str(image_path), f"0x{spec.flash_base:08X}"]
    else:
        print(f"[错误] 未找到待烧录固件 ({spec.bin_path})，请附加 -b 先编译。", file=sys.stderr)
        return False

    conn_arg = f"port={port}"
    print(f"[CubeProgrammer] 正在通过 {conn_arg} 烧录 {image_path.name} (基址 0x{spec.flash_base:08X})...")
    cmd = [str(cli), "-c", conn_arg, *write_args, "-v", "-rst"]
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        print(f"[烧录失败] STM32_Programmer_CLI 退出码={proc.returncode}", file=sys.stderr)
        return False
    print("[烧录成功] STM32CubeProgrammer 已校验并复位运行。")
    return True


def flash_via_stlink_cli(
    spec: build_mod.ProjectSpec,
    *,
    bin_override: pathlib.Path | None = None,
) -> bool:
    """使用 ST-LINK_CLI.exe 烧录."""
    cli = find_stlink_exe()
    if cli is None:
        print("[错误] 未找到 ST-LINK_CLI.exe。", file=sys.stderr)
        return False

    if bin_override is not None:
        prog_args = ["-P", str(bin_override.resolve()), f"0x{spec.flash_base:08X}"]
    elif spec.hex_path.is_file():
        prog_args = ["-P", str(spec.hex_path)]
    elif spec.bin_path.is_file():
        prog_args = ["-P", str(spec.bin_path), f"0x{spec.flash_base:08X}"]
    else:
        print(f"[错误] 未找到待烧录固件 ({spec.bin_path})，请附加 -b 先编译。", file=sys.stderr)
        return False

    print(f"[ST-LINK CLI] 正在通过 SWD 烧录 {spec.target_name}...")
    cmd = [str(cli), "-c", "SWD", *prog_args, "-V", "-Rst"]
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        print(f"[烧录失败] ST-LINK_CLI 退出码={proc.returncode}", file=sys.stderr)
        return False
    print("[烧录成功] ST-LINK_CLI 已校验并复位运行。")
    return True


def resolve_wifi_endpoint(
    wifi_arg: str | None, default_port: int, saved_cfg: dict
) -> tuple[str, int] | None:
    """解析目标 ESP8266 IP:Port（支持直接指定、读取已保存配置、或 auto 局域网自动扫描）."""
    raw = (wifi_arg or "").strip()

    if raw and raw.lower() != "auto":
        if ":" in raw:
            h, p = raw.rsplit(":", 1)
            return h.strip(), int(p)
        return raw, default_port

    # 若未显式要求重新扫描且本地保存过上次成功的 IP，先探测该 IP 是否在线（留足 2.5s 唤醒 ESP8266 休眠）
    if not raw and saved_cfg.get("wifi_host"):
        saved_host = str(saved_cfg["wifi_host"]).strip()
        saved_port = int(saved_cfg.get("wifi_port", default_port))
        ok, rtt, _ = ota_sender.tcp_ping_host(saved_host, saved_port, timeout=2.5)
        if ok:
            print(f"[Wi-Fi 定位] 已连接上次保存的 ESP8266 设备：{saved_host}:{saved_port} ({rtt} ms)")
            return saved_host, saved_port
        print(f"[Wi-Fi 定位] 上次保存的 IP ({saved_host}:{saved_port}) 未响应，转为局域网自动扫描...")

    print(f"[Wi-Fi 扫描] 正在扫描局域网内开放 TCP {default_port} 端口的 ESP8266 设备...")
    scan_res = ota_sender.scan_lan_for_esp8266(port=default_port)
    if scan_res.get("error"):
        print(f"[错误] {scan_res['error']}", file=sys.stderr)
        return None

    devices = scan_res.get("devices", [])
    prefixes = ", ".join(scan_res.get("scanned_prefixes", []))
    if not devices:
        print(
            f"[未发现设备] 已扫描网段 ({prefixes})，未发现开放端口 {default_port} 的 ESP8266。\n"
            "  请确认：1) 开发板已运行 OTA 固件并连入热点；2) 电脑与开发板在同一 2.4GHz 局域网；或手动指定 --wifi <IP>。",
            file=sys.stderr,
        )
        return None
    if len(devices) > 1:
        found_str = ", ".join(f"{d['ip']}:{d['port']}" for d in devices)
        print(
            f"[多设备提示] 发现多台开放端口 {default_port} 的设备 ({found_str})，请通过 --wifi <IP> 明确指定。",
            file=sys.stderr,
        )
        return None

    dev = devices[0]
    print(f"[Wi-Fi 定位] 自动发现 ESP8266 设备：{dev['ip']}:{dev['port']} (延迟 {dev['rtt_ms']} ms)")
    return dev["ip"], int(dev["port"])


def run_ota_transfer_cli(
    *,
    bin_path: pathlib.Path,
    mode: str,
    host: str = "",
    port: int = 5000,
    serial_port: str = "",
    profile: str = "stable",
    force: bool = False,
) -> bool:
    if not bin_path.is_file():
        print(f"[错误] 找不到待升级 BIN 文件：{bin_path}，请先运行 build.py 或附加 -b。", file=sys.stderr)
        return False

    image = bin_path.read_bytes()
    info = ota_sender.inspect_firmware(image)
    print(
        f"[OTA 校验] 固件={bin_path.name} | 大小={info['size']:,} B | CRC32={info['crc32']} | "
        f"MSP={info['msp']} | Reset={info['reset_handler']}"
    )
    if not info["size_valid"]:
        print(f"[错误] {info['warning']}", file=sys.stderr)
        return False
    if not info["vector_valid"] and not force:
        print(
            f"[拦截] {info['warning']}\n       (如确需发送，请添加 --force-vector 参数)",
            file=sys.stderr,
        )
        return False

    svc = ota_sender.OtaService()
    if mode == "wifi":
        ok, msg, _ = svc.begin_wifi_upload(host, port, profile, image, force=force)
    else:
        ok, msg, _ = svc.begin_serial_upload(serial_port, image, force=force)

    if not ok:
        print(f"[启动失败] {msg}", file=sys.stderr)
        return False

    last_bucket = -1
    while True:
        snap = svc.snapshot()
        for line in snap["new_logs"]:
            print(f"  {line}")
        bucket = int(snap["progress"] // 10) * 10
        if snap["stage"] == 4 and bucket > last_bucket:
            last_bucket = bucket
            print(
                f"  传输进度: {snap['progress']:5.1f}% "
                f"({snap['sent_bytes']:,}/{snap['total_bytes']:,} B, {snap['speed_kbps']:.1f} KB/s)"
            )
        if snap["finished"]:
            if snap["success"]:
                print("[OTA 成功] 新固件已写入 W25Q64 并触发复位，Bootloader 正在刷入内部 Flash！")
                return True
            print(f"[OTA 失败] {snap['status']}", file=sys.stderr)
            return False
        time.sleep(0.2)


def pick_serial_port(explicit_port: str | None, saved_cfg: dict) -> str | None:
    if explicit_port and explicit_port.strip().lower() != "auto":
        return explicit_port.strip()
    if ota_sender.list_ports is None:
        return saved_cfg.get("serial_port")

    ports = list(ota_sender.list_ports.comports())
    # 优先匹配常见 USB 转串口芯片 (CH340 / CP210x / FTDI / DAP UART)，过滤蓝牙虚拟串口
    usb_uart = [
        p
        for p in ports
        if any(
            k in (p.description or "").upper() or k in (p.hwid or "").upper()
            for k in ("CH340", "CP210", "FTDI", "USB-SERIAL", "VID:PID=1A86", "VID:PID=10C4")
        )
    ]
    if len(usb_uart) == 1:
        print(f"[串口定位] 自动匹配 USB 转串口：{usb_uart[0].device} ({usb_uart[0].description})")
        return usb_uart[0].device
    if saved_cfg.get("serial_port"):
        return str(saved_cfg["serial_port"])
    if len(ports) == 1:
        return ports[0].device
    return None


def flash_single_target(
    spec: build_mod.ProjectSpec,
    args: argparse.Namespace,
    saved_cfg: dict,
) -> bool:
    bin_path = pathlib.Path(args.bin).resolve() if args.bin else spec.bin_path
    method = args.method

    # 若显式传入了 --wifi 或 --serial 且未指定冲突的 --method，自动切换对应 OTA 模式
    if method == "auto":
        if args.wifi:
            method = "wifi"
        elif args.serial:
            method = "uart-ota"

    print("=" * 66)
    print(f"[准备烧录] 目标={spec.key} ({spec.target_name}) | Flash 基址=0x{spec.flash_base:08X}")

    # 分支 1: Wi-Fi 无线 OTA
    if method == "wifi":
        if not spec.supports_ota and not args.force_vector:
            print(
                f"[拒绝烧录] 目标 '{spec.key}' 起始地址为 0x{spec.flash_base:08X}，不支持通过 App Wi-Fi OTA 烧录！\n"
                "           请插上 CMSIS-DAP / ST-Link 使用有线方式烧录 Bootloader。",
                file=sys.stderr,
            )
            return False
        endpoint = resolve_wifi_endpoint(args.wifi, args.port, saved_cfg)
        if endpoint is None:
            return False
        host, port = endpoint
        ok = run_ota_transfer_cli(
            bin_path=bin_path,
            mode="wifi",
            host=host,
            port=port,
            profile=args.profile,
            force=args.force_vector,
        )
        if ok and args.save:
            saved_cfg["wifi_host"] = host
            saved_cfg["wifi_port"] = port
            save_config(saved_cfg)
            print(f"[配置已保存] 默认 Wi-Fi OTA 地址已记录至 {CONFIG_FILE.name} ({host}:{port})")
        return ok

    # 分支 2: 串口 OTA (App USART1)
    if method == "uart-ota":
        if not spec.supports_ota and not args.force_vector:
            print(
                f"[拒绝烧录] 目标 '{spec.key}' 不支持通过 App 串口 OTA 烧录，请使用有线 SWD 或 --method cubeprog --cube-port COMx (ISP)。",
                file=sys.stderr,
            )
            return False
        com_port = pick_serial_port(args.serial, saved_cfg)
        if not com_port:
            print("[错误] 未指定串口或检测到多个串口，请使用 --serial COMx 明确指定。", file=sys.stderr)
            return False
        ok = run_ota_transfer_cli(
            bin_path=bin_path,
            mode="serial",
            serial_port=com_port,
            force=args.force_vector,
        )
        if ok and args.save:
            saved_cfg["serial_port"] = com_port
            save_config(saved_cfg)
            print(f"[配置已保存] 默认串口已记录至 {CONFIG_FILE.name} ({com_port})")
        return ok

    # 分支 3: 指定 Keil (CMSIS-DAP / .uvoptx)
    if method == "keil":
        return flash_via_keil(spec, force_probe=args.force_probe)

    # 分支 4: 指定 STM32CubeProgrammer CLI
    if method == "cubeprog":
        return flash_via_cubeprog(
            spec,
            bin_override=pathlib.Path(args.bin) if args.bin else None,
            port=args.cube_port,
        )

    # 分支 5: 指定 ST-LINK_CLI
    if method == "stlink":
        return flash_via_stlink_cli(
            spec,
            bin_override=pathlib.Path(args.bin) if args.bin else None,
        )

    # 分支 6: 智能自动选择 (auto)
    probes = detect_usb_debug_probes()
    if probes["cmsis_dap"]:
        print(f"[自动通道] 检测到 CMSIS-DAP 调试器 ({probes['cmsis_dap'][0].split('|')[0]}) → 使用 Keil UV4 烧录")
        return flash_via_keil(spec, force_probe=True)

    if probes["stlink"] or probes["jlink"]:
        if find_cubeprog_exe() is not None:
            print("[自动通道] 检测到 ST-Link/J-Link 调试器 → 使用 STM32CubeProgrammer 烧录")
            return flash_via_cubeprog(spec, bin_override=pathlib.Path(args.bin) if args.bin else None)
        if probes["stlink"] and find_stlink_exe() is not None:
            print("[自动通道] 检测到 ST-Link 调试器 → 使用 ST-LINK_CLI 烧录")
            return flash_via_stlink_cli(spec, bin_override=pathlib.Path(args.bin) if args.bin else None)

    # 若未插入有线调试器且目标支持无线 OTA (如 app)，自动走 ESP8266 Wi-Fi OTA！
    if spec.supports_ota:
        print("[自动通道] 未检测到有线 SWD 调试器，自动切换至 ESP8266 Wi-Fi 无线 OTA 通道...")
        endpoint = resolve_wifi_endpoint(None, args.port, saved_cfg)
        if endpoint is not None:
            host, port = endpoint
            return run_ota_transfer_cli(
                bin_path=bin_path,
                mode="wifi",
                host=host,
                port=port,
                profile=args.profile,
                force=args.force_vector,
            )
        return False

    print(
        f"[无法烧录] 目标 '{spec.key}' 需要有线 SWD 调试器，但当前未检测到已连接的 CMSIS-DAP 或 ST-Link。",
        file=sys.stderr,
    )
    return False


def check_all_channels() -> int:
    print("=== 烧录工具与硬件通道自检 ===")
    try:
        uv4 = build_mod.find_uv4_exe()
        print(f"  [OK] Keil UV4 CLI           : {uv4}")
    except FileNotFoundError as exc:
        print(f"  [MISS] Keil UV4 CLI         : {exc}")

    cube = find_cubeprog_exe()
    print(f"  [{'OK' if cube else 'MISS'}] STM32CubeProgrammer CLI : {cube or '未找到'}")

    stlink = find_stlink_exe()
    print(f"  [{'OK' if stlink else 'MISS'}] ST-LINK Utility CLI     : {stlink or '未找到'}")
    print(f"  [OK] ESP8266 OTA 模块       : {OTA_TOOLS_DIR / 'ota_sender.py'}")

    print("\n=== 当前已连接 USB 调试器 ===")
    probes = detect_usb_debug_probes()
    any_probe = False
    for kind, items in probes.items():
        for item in items:
            any_probe = True
            print(f"  - [{kind.upper()}] {item}")
    if not any_probe:
        print("  (当前未检测到已插入的 CMSIS-DAP / ST-Link / J-Link 有线调试器)")

    print("\n=== 当前可用串口 ===")
    if ota_sender.list_ports is not None:
        ports = list(ota_sender.list_ports.comports())
        if ports:
            for p in ports:
                print(f"  - {p.device:<6} : {p.description}")
        else:
            print("  (未检测到串口)")
    else:
        print("  (未安装 pyserial)")

    saved = load_saved_config()
    if saved:
        print(f"\n=== 已保存默认配置 ({CONFIG_FILE.name}) ===")
        print(f"  {saved}")

    print("\n=== 局域网 ESP8266 (TCP 5000) 快速探测 ===")
    scan_res = ota_sender.scan_lan_for_esp8266(port=5000)
    prefixes = ", ".join(scan_res.get("scanned_prefixes", []))
    devs = scan_res.get("devices", [])
    if devs:
        for d in devs:
            print(f"  - [在线] {d['ip']}:{d['port']} (延迟 {d['rtt_ms']} ms)")
    else:
        print(f"  (已扫描 {prefixes or '无局域网'}，暂未发现开放 5000 端口的在线设备)")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="STM32 全通道自动烧录脚本 (flash.py) —— 支持一键先编译后烧录"
    )
    parser.add_argument(
        "target",
        nargs="?",
        default="app",
        help="烧录目标：app (默认, OTA_Bpotloader) | bootloader | aaa | all | .uvprojx 路径",
    )
    build_group = parser.add_mutually_exclusive_group()
    build_group.add_argument(
        "-b", "--build", action="store_true", help="烧录前先执行增量编译 (Build)"
    )
    build_group.add_argument(
        "-r", "--rebuild", action="store_true", help="烧录前先执行全量重编译 (Rebuild)"
    )
    parser.add_argument(
        "-m",
        "--method",
        choices=["auto", "wifi", "uart-ota", "keil", "cubeprog", "stlink"],
        default="auto",
        help="烧录通道（默认 auto：优先已插有线调试器，App 无调试器时自动走 ESP8266 Wi-Fi OTA）",
    )
    parser.add_argument(
        "--wifi",
        metavar="IP[:PORT]|auto",
        help="使用 ESP8266 Wi-Fi 无线 OTA 烧录（可填具体 IP 如 192.168.1.105 或 auto 自动扫描）",
    )
    parser.add_argument(
        "--port", type=int, default=5000, help="ESP8266 TCP 端口（默认 5000）"
    )
    parser.add_argument(
        "--profile",
        choices=list(ota_sender.WIFI_PROFILES.keys()),
        default="stable",
        help="Wi-Fi OTA 发送速率档位（默认 stable 稳定防溢出）",
    )
    parser.add_argument(
        "--serial",
        metavar="COMx|auto",
        help="使用 App USART1 串口 OTA 烧录（如 COM5 或 auto 自动识别 CH340/CP210x）",
    )
    parser.add_argument(
        "--cube-port",
        default="SWD",
        help="STM32CubeProgrammer 接口参数（默认 SWD，也可填 USB1 或 COM5 走系统 ISP）",
    )
    parser.add_argument(
        "--bin", help="手动指定要烧录的外部 .bin 文件路径（默认使用工程构建输出）"
    )
    parser.add_argument(
        "--save", action="store_true", help="烧录成功后将本次 Wi-Fi IP / 串口保存为默认配置"
    )
    parser.add_argument(
        "--force-probe", action="store_true", help="Keil 烧录模式下跳过 USB 调试器预检强制调用 UV4"
    )
    parser.add_argument(
        "--force-vector", action="store_true", help="OTA 模式下忽略 Cortex-M3 向量表地址检查"
    )
    parser.add_argument(
        "--check", action="store_true", help="自检本机所有烧录工具、已连调试器、串口及局域网 ESP8266 状态"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.check:
        return check_all_channels()

    try:
        specs = build_mod.resolve_targets(args.target)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2

    # 若指定了 -b / -r，先自动调用 build.py 完成编译
    if args.build or args.rebuild:
        compile_mode = "rebuild" if args.rebuild else "build"
        for spec in specs:
            res = build_mod.build_project(spec, mode=compile_mode)
            if not res.success:
                print(f"[中止] {spec.key} 编译未通过，已取消烧录。", file=sys.stderr)
                return 1

    saved_cfg = load_saved_config()
    for spec in specs:
        ok = flash_single_target(spec, args, saved_cfg)
        if not ok:
            print("=" * 66)
            return 1

    print("=" * 66)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
