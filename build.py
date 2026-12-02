"""STM32 Keil MDK 无界面自动编译脚本 (适配远程编译 / 自动化流水线).

已绑定本机工具链路径:
- Keil uVision CLI : E:\\ewadf\\UV4\\UV4.exe (MDK V5.36.0.0)
- ARMCC FromELF    : E:\\ewadf\\ARM\\ARMCC\\Bin\\fromelf.exe (V5.06 update 7)

常用命令示例:
  py build.py                  # 默认增量编译 App (OTA_Bpotloader)
  py build.py -r               # 全量重编译 App (Rebuild)
  py build.py bootloader       # 编译 Bootloader
  py build.py all -r           # 全量重编译 Bootloader + App
  py build.py aaa              # 编译 aaa 工程并自动生成 aaa.bin
  py build.py --check          # 检查本机编译环境与工程状态
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zlib


WORKSPACE_ROOT = pathlib.Path(__file__).resolve().parent

# 本机实测 IDE 路径（支持通过环境变量 KEIL_UV4 / KEIL_FROMELF 覆盖）
DEFAULT_KEIL_ROOT = pathlib.Path(r"E:\ewadf")
CANDIDATE_UV4_PATHS = [
    DEFAULT_KEIL_ROOT / "UV4" / "UV4.exe",
    pathlib.Path(r"C:\Keil_v5\UV4\UV4.exe"),
    pathlib.Path(r"D:\Keil_v5\UV4\UV4.exe"),
    pathlib.Path(r"E:\Keil_v5\UV4\UV4.exe"),
]
CANDIDATE_FROMELF_PATHS = [
    DEFAULT_KEIL_ROOT / "ARM" / "ARMCC" / "Bin" / "fromelf.exe",
    DEFAULT_KEIL_ROOT / "ARM" / "ARMCLANG" / "bin" / "fromelf.exe",
    pathlib.Path(r"C:\Keil_v5\ARM\ARMCC\Bin\fromelf.exe"),
    pathlib.Path(r"D:\Keil_v5\ARM\ARMCC\Bin\fromelf.exe"),
]


@dataclass
class ProjectSpec:
    key: str
    description: str
    uvprojx: pathlib.Path
    target_name: str
    output_dir: pathlib.Path
    output_name: str
    flash_base: int
    supports_ota: bool = False
    mirror_bins: tuple[pathlib.Path, ...] = ()

    @property
    def axf_path(self) -> pathlib.Path:
        return self.output_dir / f"{self.output_name}.axf"

    @property
    def hex_path(self) -> pathlib.Path:
        return self.output_dir / f"{self.output_name}.hex"

    @property
    def bin_path(self) -> pathlib.Path:
        return self.output_dir / f"{self.output_name}.bin"


PROJECTS: dict[str, ProjectSpec] = {
    "app": ProjectSpec(
        key="app",
        description="App 主程序 (OTA_Bpotloader, 起始地址 0x08008000, 支持 ESP8266 Wi-Fi/串口 OTA)",
        uvprojx=WORKSPACE_ROOT / "OTA_Bpotloader" / "MDK-ARM" / "OTA_Bpotloader.uvprojx",
        target_name="OTA_Bpotloader",
        output_dir=WORKSPACE_ROOT / "OTA_Bpotloader" / "MDK-ARM" / "OTA_Bpotloader",
        output_name="OTA_Bpotloader",
        flash_base=0x08008000,
        supports_ota=True,
        mirror_bins=(WORKSPACE_ROOT / "OTA_Bpotloader" / "bin" / "OTA_Bpotloader.bin",),
    ),
    "bootloader": ProjectSpec(
        key="bootloader",
        description="Bootloader 引导程序 (bootloader_code, 起始地址 0x08000000)",
        uvprojx=WORKSPACE_ROOT / "bootloader_code" / "MDK-ARM" / "Bootloader.uvprojx",
        target_name="Bootloader",
        output_dir=WORKSPACE_ROOT / "bootloader_code" / "MDK-ARM" / "Bootloader",
        output_name="Bootloader",
        flash_base=0x08000000,
        supports_ota=False,
    ),
    "aaa": ProjectSpec(
        key="aaa",
        description="aaa 测试工程 (STM32F103C8, 起始地址 0x08000000)",
        uvprojx=WORKSPACE_ROOT / "aaa" / "MDK-ARM" / "aaa.uvprojx",
        target_name="aaa",
        output_dir=WORKSPACE_ROOT / "aaa" / "MDK-ARM" / "aaa",
        output_name="aaa",
        flash_base=0x08000000,
        supports_ota=False,
    ),
}

TARGET_ALIASES: dict[str, str] = {
    "app": "app",
    "ota": "app",
    "ota_bpotloader": "app",
    "ota_bootloader": "app",
    "bootloader": "bootloader",
    "boot": "bootloader",
    "bootloader_code": "bootloader",
    "aaa": "aaa",
}


@dataclass
class BuildResult:
    success: bool
    spec: ProjectSpec
    uv4_exit_code: int
    errors: int
    warnings: int
    elapsed_seconds: float
    code_size: int = 0
    ro_data: int = 0
    rw_data: int = 0
    zi_data: int = 0
    bin_size: int = 0
    crc32: str = ""
    msp: str = ""
    reset_handler: str = ""
    log_text: str = ""


def find_uv4_exe() -> pathlib.Path:
    env_val = os.environ.get("KEIL_UV4", "").strip()
    if env_val:
        p = pathlib.Path(env_val)
        if p.is_file():
            return p
    for candidate in CANDIDATE_UV4_PATHS:
        if candidate.is_file():
            return candidate
    which_hit = shutil.which("UV4.exe") or shutil.which("UV4")
    if which_hit:
        return pathlib.Path(which_hit)
    raise FileNotFoundError(
        "未找到 Keil UV4.exe，请检查 E:\\ewadf\\UV4\\UV4.exe 或设置环境变量 KEIL_UV4。"
    )


def find_fromelf_exe() -> pathlib.Path | None:
    env_val = os.environ.get("KEIL_FROMELF", "").strip()
    if env_val:
        p = pathlib.Path(env_val)
        if p.is_file():
            return p
    for candidate in CANDIDATE_FROMELF_PATHS:
        if candidate.is_file():
            return candidate
    which_hit = shutil.which("fromelf.exe") or shutil.which("fromelf")
    return pathlib.Path(which_hit) if which_hit else None


def parse_uvprojx_spec(uvprojx_path: pathlib.Path) -> ProjectSpec:
    """支持直接传入任意 .uvprojx 文件路径动态解析目标配置."""
    uvprojx_path = uvprojx_path.resolve()
    tree = ET.parse(uvprojx_path)
    root = tree.getroot()
    target_el = root.find("./Targets/Target")
    if target_el is None:
        raise ValueError(f"无法在 {uvprojx_path} 中找到 <Target> 节点。")

    target_name = (target_el.findtext("TargetName") or uvprojx_path.stem).strip()
    out_dir_raw = (target_el.findtext("./TargetOption/TargetCommonOption/OutputDirectory") or "").strip()
    out_name = (target_el.findtext("./TargetOption/TargetCommonOption/OutputName") or target_name).strip()
    out_dir_clean = out_dir_raw.replace("\\", "/").strip("/")
    output_dir = (uvprojx_path.parent / out_dir_clean).resolve() if out_dir_clean else uvprojx_path.parent

    irom_start = target_el.findtext(
        "./TargetOption/TargetArmAds/ArmAdsMisc/OnChipMemories/IROM/StartAddress"
    )
    flash_base = 0x08000000
    if irom_start:
        try:
            flash_base = int(irom_start.strip(), 0)
        except ValueError:
            pass

    return ProjectSpec(
        key=target_name,
        description=f"自定义 Keil 工程 ({uvprojx_path.name})",
        uvprojx=uvprojx_path,
        target_name=target_name,
        output_dir=output_dir,
        output_name=out_name,
        flash_base=flash_base,
        supports_ota=(flash_base == 0x08008000),
    )


def resolve_targets(target_arg: str) -> list[ProjectSpec]:
    key_lower = target_arg.strip().lower()
    if key_lower == "all":
        return [PROJECTS["bootloader"], PROJECTS["app"]]
    if key_lower in TARGET_ALIASES:
        return [PROJECTS[TARGET_ALIASES[key_lower]]]

    candidate = pathlib.Path(target_arg)
    if not candidate.is_absolute():
        candidate = (WORKSPACE_ROOT / candidate).resolve()
    if candidate.is_dir():
        found = list(candidate.rglob("*.uvprojx"))
        if len(found) == 1:
            return [parse_uvprojx_spec(found[0])]
        raise ValueError(f"目录 {candidate} 下找到 {len(found)} 个 .uvprojx 文件，请指定具体路径。")
    if candidate.is_file() and candidate.suffix.lower() == ".uvprojx":
        return [parse_uvprojx_spec(candidate)]

    valid_names = ", ".join(["app", "bootloader", "aaa", "all"])
    raise ValueError(f"未知工程目标 '{target_arg}'。可选值：{valid_names} 或 .uvprojx 路径。")


def read_text_auto_encoding(path: pathlib.Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def generate_bin_with_fromelf(axf_path: pathlib.Path, bin_path: pathlib.Path) -> None:
    fromelf_exe = find_fromelf_exe()
    if fromelf_exe is None:
        raise FileNotFoundError("未找到 fromelf.exe，无法从 .axf 生成 .bin 文件。")
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(fromelf_exe), "--bin", "--output", str(bin_path), str(axf_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0 or not bin_path.is_file():
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"fromelf 生成 BIN 失败 (code={proc.returncode}): {detail}")


def build_project(
    spec: ProjectSpec,
    *,
    mode: str = "build",
    strict_warnings: bool = False,
    timeout_seconds: int = 300,
    verbose: bool = False,
) -> BuildResult:
    """调用 Keil UV4.exe 无界面编译单个工程.

    mode: "build" (-b 增量编译) | "rebuild" (-r 全量重编译) | "clean" (-c 清理)
    """
    uv4_exe = find_uv4_exe()
    if not spec.uvprojx.is_file():
        raise FileNotFoundError(f"找不到 Keil 工程文件：{spec.uvprojx}")

    flag_map = {"build": "-b", "rebuild": "-r", "clean": "-c"}
    if mode not in flag_map:
        raise ValueError(f"未知编译模式：{mode}")

    log_path = spec.uvprojx.parent / f".uv4_{spec.target_name}_build.log"
    if log_path.exists():
        log_path.unlink()

    action_label = {"build": "增量编译", "rebuild": "全量重编译", "clean": "清理工程"}[mode]
    print("=" * 66)
    print(f"[{action_label}] {spec.description}")
    print(f"  工程路径 : {spec.uvprojx}")
    print(f"  IDE 工具 : {uv4_exe}")
    print("-" * 66)

    cmd = [
        str(uv4_exe),
        "-j0",
        flag_map[mode],
        str(spec.uvprojx),
        "-t",
        spec.target_name,
        "-o",
        str(log_path),
    ]

    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(spec.uvprojx.parent), timeout=timeout_seconds)
    elapsed = time.perf_counter() - t0

    log_text = read_text_auto_encoding(log_path) if log_path.is_file() else ""
    if log_path.is_file():
        try:
            log_path.unlink()
        except OSError:
            pass

    if mode == "clean":
        ok = proc.returncode in (0, 1)
        print(f"  清理完成 (UV4 退出码={proc.returncode}, 耗时 {elapsed:.2f}s)")
        return BuildResult(
            success=ok,
            spec=spec,
            uv4_exit_code=proc.returncode,
            errors=0 if ok else 1,
            warnings=0,
            elapsed_seconds=elapsed,
            log_text=log_text,
        )

    # 解析 Error / Warning 计数与 Program Size
    err_count = 0
    warn_count = 0
    summary_match = re.search(r"-\s*(\d+)\s+Error\(s\),\s*(\d+)\s+Warning\(s\)", log_text)
    if summary_match:
        err_count = int(summary_match.group(1))
        warn_count = int(summary_match.group(2))
    elif proc.returncode >= 2:
        err_count = 1

    code_sz = ro_sz = rw_sz = zi_sz = 0
    size_match = re.search(
        r"Program Size:\s*Code=(\d+)\s+RO-data=(\d+)\s+RW-data=(\d+)\s+ZI-data=(\d+)",
        log_text,
    )
    if size_match:
        code_sz, ro_sz, rw_sz, zi_sz = (int(x) for x in size_match.groups())

    # 打印编译告警/错误诊断行（方便远程终端直接定位源码行号）
    if verbose or err_count > 0 or warn_count > 0:
        for line in log_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if verbose or any(
                kw in stripped.lower() for kw in ("error:", "warning:", "fatal", "undefined", "cannot ")
            ):
                print(f"  {stripped}")

    # UV4 退出码: 0=无错误无警告, 1=仅有警告(0 Error), >=2=存在错误
    build_ok = (err_count == 0) and (proc.returncode in (0, 1))
    if strict_warnings and warn_count > 0:
        build_ok = False

    if not build_ok:
        print(f"[编译失败] {err_count} Error(s), {warn_count} Warning(s) (UV4 退出码={proc.returncode})")
        if not verbose and log_text:
            print("--- 原始构建日志 ---")
            print(log_text.strip())
        return BuildResult(
            success=False,
            spec=spec,
            uv4_exit_code=proc.returncode,
            errors=err_count,
            warnings=warn_count,
            elapsed_seconds=elapsed,
            log_text=log_text,
        )

    if not spec.axf_path.is_file():
        raise RuntimeError(f"编译报告成功但未找到输出文件：{spec.axf_path}")

    # 若工程未配置 AfterMake fromelf 或 .bin 旧于 .axf，则自动调用 fromelf 生成 .bin
    if (not spec.bin_path.is_file()) or (
        spec.bin_path.stat().st_mtime + 0.5 < spec.axf_path.stat().st_mtime
    ):
        generate_bin_with_fromelf(spec.axf_path, spec.bin_path)

    # 同步镜像 BIN 目录（如 OTA_Bpotloader/bin/OTA_Bpotloader.bin）
    for mirror in spec.mirror_bins:
        mirror.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(spec.bin_path, mirror)

    bin_bytes = spec.bin_path.read_bytes()
    crc32_hex = f"{zlib.crc32(bin_bytes) & 0xFFFFFFFF:08X}"
    msp_hex = reset_hex = "N/A"
    if len(bin_bytes) >= 8:
        msp_val, reset_val = struct.unpack_from("<II", bin_bytes, 0)
        msp_hex = f"0x{msp_val:08X}"
        reset_hex = f"0x{reset_val:08X}"

    flash_used = code_sz + ro_sz + rw_sz
    ram_used = rw_sz + zi_sz
    print(f"  编译结果 : 成功 ({err_count} Error, {warn_count} Warning, 耗时 {elapsed:.2f}s)")
    if flash_used > 0:
        print(
            f"  资源占用 : Flash = {flash_used:,} B ({flash_used / 1024:.2f} KB) | "
            f"RAM = {ram_used:,} B ({ram_used / 1024:.2f} KB)"
        )
    print(f"  输出固件 : {spec.bin_path}")
    for mirror in spec.mirror_bins:
        print(f"  同步副本 : {mirror}")
    print(
        f"  固件校验 : 大小={len(bin_bytes):,} B | CRC32={crc32_hex} | "
        f"MSP={msp_hex} | Reset={reset_hex}"
    )

    return BuildResult(
        success=True,
        spec=spec,
        uv4_exit_code=proc.returncode,
        errors=err_count,
        warnings=warn_count,
        elapsed_seconds=elapsed,
        code_size=code_sz,
        ro_data=ro_sz,
        rw_data=rw_sz,
        zi_data=zi_sz,
        bin_size=len(bin_bytes),
        crc32=crc32_hex,
        msp=msp_hex,
        reset_handler=reset_hex,
        log_text=log_text,
    )


def check_environment() -> int:
    print("=== Keil MDK 编译环境自检 ===")
    try:
        uv4 = find_uv4_exe()
        print(f"  [OK] UV4.exe     : {uv4}")
    except FileNotFoundError as exc:
        print(f"  [ERR] {exc}")
        return 1

    fromelf = find_fromelf_exe()
    if fromelf:
        print(f"  [OK] fromelf.exe : {fromelf}")
    else:
        print("  [WARN] 未找到独立 fromelf.exe（部分未配 AfterMake 的工程无法额外转 .bin）")

    print("\n=== 已注册工程列表 ===")
    for key, spec in PROJECTS.items():
        exists = "存在" if spec.uvprojx.is_file() else "缺失"
        bin_info = (
            f"{spec.bin_path.stat().st_size} B" if spec.bin_path.is_file() else "尚未生成"
        )
        print(f"  - {key:<10} : [{exists}] {spec.uvprojx}  (当前 BIN: {bin_info})")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="STM32 Keil MDK 无界面自动编译脚本 (build.py)"
    )
    parser.add_argument(
        "target",
        nargs="?",
        default="app",
        help="编译目标：app (默认, OTA_Bpotloader) | bootloader | aaa | all | 任意 .uvprojx 路径",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "-r", "--rebuild", action="store_true", help="全量重新编译 (Rebuild)"
    )
    mode_group.add_argument(
        "-c", "--clean", action="store_true", help="仅清理构建产物 (Clean)"
    )
    parser.add_argument(
        "--strict", action="store_true", help="将编译警告视为失败"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="输出完整 Keil 构建日志"
    )
    parser.add_argument(
        "--timeout", type=int, default=300, help="单工程编译超时时间（秒，默认 300）"
    )
    parser.add_argument(
        "--check", action="store_true", help="检查 Keil IDE 工具链路径与各工程状态"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.check:
        return check_environment()

    try:
        specs = resolve_targets(args.target)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2

    mode = "rebuild" if args.rebuild else ("clean" if args.clean else "build")

    all_ok = True
    for spec in specs:
        try:
            res = build_project(
                spec,
                mode=mode,
                strict_warnings=args.strict,
                timeout_seconds=args.timeout,
                verbose=args.verbose,
            )
            if not res.success:
                all_ok = False
                break
        except Exception as exc:
            print(f"[异常] {spec.key} 构建出错：{exc}", file=sys.stderr)
            all_ok = False
            break

    print("=" * 66)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
