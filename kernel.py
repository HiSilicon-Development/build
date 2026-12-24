#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Cross-build board-specific ARM64 kernels and matching V4L2 FFmpeg userspace.

Kernel sources come from workspace/kernel, handoff sources from scripts/boot.
CV200 uses the bundled C51 by default; --c51-firmware selects a matching input.
1004 shares Image/modules across independently packaged mxl214 and r858 RF variants.
CM311-5S builds open-source TF-A BL31 and a standalone A32-to-A64 bundle alongside its ARM64 uImage.
The build does not create a rootfs, access target devices, or download firmware.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import platform
import shlex
import shutil
import struct
import subprocess
import tarfile
import sys
import zlib

CV200_BOARDS = ("1001", "1002", "1004", "1006")
MV310_BOARDS = ("hg680ka", "hg680kb")
BOARDS = (*CV200_BOARDS, *MV310_BOARDS, "cm311-5s", "cm311-3")
DTBS_1004 = {
    "mxl214": "hi3798cv200-dvbip-1004-mxl214.dtb",
    "r858": "hi3798cv200-dvbip-1004-r858.dtb",
}
BOARD_ALIASES = {
    "1004-mxl214": ("1004", "mxl214"),
    "1004-r858": ("1004", "r858"),
}
BOARD_CHOICES = ("1001", "1002", "1004", "1004-mxl214", "1004-r858", "1006", "hg680ka", "hg680kb", "cm311-5s", "cm311-3")
EXPECTED_MODELS = {
    ("1001", None): "Gehua DVB-IP1001",
    ("1002", None): "Gehua DVB-IP1002",
    ("1004", "mxl214"): "Gehua DVB-IP1004 (MxL214)",
    ("1004", "r858"): "Gehua DVB-IP1004 (R858)",
    ("1006", None): "Gehua DVB-IP1006",
    ("hg680ka", None): "FiberHome HG680-KA",
    ("hg680kb", None): "FiberHome HG680-KB",
    ("cm311-3", None): "China Mobile CM311-3 (MStar MSO9385)",
}
MIB = 1024 * 1024
CM311_LOAD = 0x02000000
CM311_BL31 = 0x08020000
CM311_BL31_WINDOW = 2 * MIB
CM311_DTB_SLOT = 64 * 1024
# Normalized 5-partition p4 layout: 2 MiB BL31 + 64 KiB DTB + 8 MiB gzip uImage window.
CM311_UIMAGE_MAX = 8 * MIB
MSO9385_LOAD = 0x20280000
MSO9385_BOOT_MAX = 24 * MIB
TFA_BL31_WINDOW = 0x40000  # 256 KiB (0x11000000..0x11040000)
TFA_PLAT_FOR_BOARD = {
    "1001": "dvbip",
    "1002": "dvbip",
    "1004": "dvbip",
    "1006": "dvbip",
    "hg680ka": "hi3798mv310",
    "hg680kb": "hi3798mv310",
    "cm311-5s": "gk6323v100c",
}
TFA_PLAT_SOURCES_BY_PLAT = {
    "dvbip": (
        "plat/hisilicon/dvbip/platform.mk",
        "plat/hisilicon/dvbip/include/platform_def.h",
        "plat/hisilicon/dvbip/reset.S",
        "plat/hisilicon/dvbip/platform.c",
        "plat/hisilicon/dvbip/apll1200.c",
        "plat/hisilicon/dvbip/advca.h",
        "plat/hisilicon/dvbip/advca.c",
        "plat/hisilicon/dvbip/sip.c",
        "plat/hisilicon/dvbip/cvpm.h",
        "plat/hisilicon/dvbip/cvpm.c",
        "plat/hisilicon/dvbip/cvpm-resume.S",
        "plat/hisilicon/dvbip/cvpm-wake32.S",
        "plat/hisilicon/dvbip/prepare-cvpm.py",
    ),
    "hi3798mv310": (
        "plat/hisilicon/hi3798mv310/platform.mk",
        "plat/hisilicon/hi3798mv310/include/platform_def.h",
        "plat/hisilicon/hi3798mv310/include/plat_macros.S",
        "plat/hisilicon/hi3798mv310/mv310_private.h",
        "plat/hisilicon/hi3798mv310/reset.S",
        "plat/hisilicon/hi3798mv310/platform.c",
        "plat/hisilicon/hi3798mv310/psci.c",
    ),
    "gk6323v100c": (
        "plat/hisilicon/gk6323v100c/platform.mk",
        "plat/hisilicon/gk6323v100c/include/platform_def.h",
        "plat/hisilicon/gk6323v100c/include/plat_macros.S",
        "plat/hisilicon/gk6323v100c/gk6323_private.h",
        "plat/hisilicon/gk6323v100c/reset.S",
        "plat/hisilicon/gk6323v100c/gic.c",
        "plat/hisilicon/gk6323v100c/platform.c",
        "plat/hisilicon/gk6323v100c/psci.c",
    ),
}
TFA_PLAT_SOURCES = TFA_PLAT_SOURCES_BY_PLAT["dvbip"]


def tfa_plat_sources(board: str) -> tuple[str, ...]:
    return TFA_PLAT_SOURCES_BY_PLAT[TFA_PLAT_FOR_BOARD[board]]
CV200_C51_BYTES = 21468
CV200_C51_SHA256 = "1ae4b66809f09bce59469c71bcba649856c66f9bcd24366cf0f5b741697959e0"
CV200_C51_DEFAULT = "scripts/boot/hi3798cv200-pm-c51.bin"
CV200_C51_SOURCE = (
    "https://github.com/JasonFreeLab/HiSTBLinuxV100R005C00SPC060/blob/"
    "a82e5fee18a794ecdf28401b21c25cddec0d21fb/"
    "source/component/pm/c51/output_ca_release.txt"
)
ANDROID_OFFSET = 0x20000
UIMAGE_OFFSET = 0x24000
HG680KA_BOOTARGS = (
    "console=ttyAMA0,115200 "
    "root=/dev/mmcblk0p5 rootfstype=ext4 rootwait rw "
    "blkdevparts=mmcblk0:4M(fastboot),4M(bootargs),1M(hwconfig),16M(kernel),-(rootfs) "
    "mem=1G loglevel=4 clk_ignore_unused fw_devlink=off net.ifnames=0"
)
HG680KB_BOOTARGS = (
    "console=tty1 console=ttyAMA0,115200 "
    "root=/dev/mmcblk0p5 rootfstype=ext4 rootwait rw "
    "blkdevparts=mmcblk0:4M(fastboot),4M(bootargs),1M(hwconfig),16M(kernel),-(rootfs) "
    "loglevel=4 clk_ignore_unused fw_devlink=off net.ifnames=0"
)
CM311_5S_BOOTARGS = (
    "earlycon=pl011,0xf8b00000 console=ttyAMA0,115200n8 "
    "blkdevparts=mmcblk0:1M(fastboot),1M(bootargs),1M(hwconfig),16M(kernel),-(rootfs) "
    "root=/dev/mmcblk0p5 rootfstype=ext4 rootwait rw net.ifnames=0"
)


def resolve_board_selection(raw_boards: str | None, variant_1004: str | None) -> tuple[list[str], str]:
    """Expand --boards (including 1004-mxl214 / 1004-r858 aliases) and resolve 1004 variant."""
    if not raw_boards:
        return [], variant_1004 or "all"
    if raw_boards == "all":
        return list(BOARDS), variant_1004 or "all"
    tokens = raw_boards.split(",")
    if not tokens or len(set(tokens)) != len(tokens) or any(t not in BOARD_CHOICES for t in tokens):
        raise ValueError("--boards must be all or a unique comma-separated subset of " + ",".join(BOARD_CHOICES))
    boards: list[str] = []
    alias_variants: list[str] = []
    has_plain_1004 = "1004" in tokens
    for token in tokens:
        if token in BOARD_ALIASES:
            base, variant = BOARD_ALIASES[token]
            if has_plain_1004:
                raise ValueError("cannot combine 1004 with 1004-mxl214 or 1004-r858")
            alias_variants.append(variant)
            if base not in boards:
                boards.append(base)
        else:
            boards.append(token)
    if alias_variants:
        resolved_variant = "all" if len(alias_variants) == len(DTBS_1004) else alias_variants[0]
        if variant_1004 is not None and variant_1004 != resolved_variant:
            raise ValueError(f"--1004-variant {variant_1004} conflicts with selected 1004 alias")
        return boards, resolved_variant
    if variant_1004 is not None and "1004" not in boards:
        raise ValueError("--1004-variant requires board 1004")
    return boards, variant_1004 or "all"
def build_environment() -> dict[str, str]:
    """Keep installed host tools, not inherited Make/compiler overrides."""
    env = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR", "SOURCE_DATE_EPOCH")
           if name in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin")
    if "/usr/sbin" not in env["PATH"].split(os.pathsep):
        env["PATH"] += os.pathsep + "/usr/sbin"
    env.update({"LANG": "C", "LC_ALL": "C"})
    return env


ENV = build_environment()
ENV.update({
    "SOURCE_DATE_EPOCH": "0", "KBUILD_BUILD_TIMESTAMP": "Thu Jan 1 00:00:00 UTC 1970",
    "KBUILD_BUILD_USER": "community", "KBUILD_BUILD_HOST": "community",
    "KBUILD_BUILD_VERSION": "1",
})


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run(args: list[object], *, capture: bool = False) -> str:
    command = [str(arg) for arg in args]
    print("+ " + shlex.join(command), flush=True)
    result = subprocess.run(command, env=ENV, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout if capture else ""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inside(path: Path, root: Path) -> Path:
    require(path.resolve().is_relative_to(root), f"path escapes {root}: {path}")
    return path


def output_directory(path: Path, root: Path) -> Path:
    inside(path, root)
    require(not path.is_symlink(), f"output directory must not be a symlink: {path}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def output_file(path: Path, root: Path) -> Path:
    inside(path, root)
    require(not path.is_symlink(), f"output file must not be a symlink: {path}")
    require(not path.exists() or path.is_file(), f"not a regular output file: {path}")
    return path


def make_command(kernel: Path, out: Path) -> list[object]:
    return ["make", "--no-print-directory", "-C", kernel, f"O={out}",
            "ARCH=arm64", "LLVM=1", "LLVM_IAS=1", "CROSS_COMPILE=aarch64-linux-gnu-",
            "CC=clang", "LD=ld.lld", "HOSTCC=gcc", "HOSTCXX=g++", "LOCALVERSION="]


def read_config(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        if line.startswith("CONFIG_") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
        elif line.startswith("# CONFIG_") and line.endswith(" is not set"):
            values[line[2:-11]] = "n"
    return values


def validate_config(path: Path, suffix: str, ec: bool) -> None:
    values = read_config(path)
    for key in ("ARM64", "MODULES", "MODULE_UNLOAD", "MODVERSIONS", "SMP"):
        require(values.get("CONFIG_" + key) == "y", f"missing ABI option CONFIG_{key}=y")
    require(values.get("CONFIG_LOCALVERSION") == json.dumps(suffix), "board LOCALVERSION mismatch")
    require(values.get("CONFIG_LOCALVERSION_AUTO", "n") == "n", "automatic release suffix enabled")
    require(values.get("CONFIG_CPU_BIG_ENDIAN", "n") == "n", "handoff requires little-endian ARM64")
    require(values.get("CONFIG_INITRAMFS_SOURCE", '""') == '""', "embedded initramfs is not supported")
    require(values.get("CONFIG_EXTRA_FIRMWARE", '""') == '""', "embedded external firmware is not supported")
    require(values.get("CONFIG_HI3798MV310_IRQ_PROBE", "n") == "n", "RAM IRQ diagnostics enabled")
    if ec:
        for key in ("HISILICON_FESTA_PHY", "FHANDLE", "AUTOFS_FS", "SECCOMP"):
            require(values.get("CONFIG_" + key) == "y", f"missing EC flashboot option {key}")


def validate_dtb(path: Path, board: str, variant: str | None = None) -> str:
    raw = path.read_bytes()
    require(len(raw) >= 40, "DTB is shorter than its header")
    magic, size = struct.unpack_from(">II", raw)
    require(magic == 0xd00dfeed and size == len(raw), "DTB size/magic mismatch")
    compatibles = run(["fdtget", "-t", "s", path, "/", "compatible"], capture=True).split()
    if board == "cm311-5s":
        require(compatibles == ["chinamobile,cm311-5s-zg", "goke,gk6323v100c"],
                "DTB compatible mismatch for CM311-5S")
        require(size < CM311_DTB_SLOT, "CM311-5S DTB leaves no room for bootloader fixups")
        bootargs = run(["fdtget", "-t", "s", path, "/chosen", "bootargs"], capture=True).strip()
        require(bootargs == CM311_5S_BOOTARGS, "CM311-5S DTB bootargs mismatch")
        return "gk6323v100c"
    if board == "cm311-3":
        require("cmcc,cm311-3" in compatibles and "mstar,mso9385" in compatibles,
                "DTB compatible mismatch for CM311-3 (MSO9385)")
        model = run(["fdtget", "-t", "s", path, "/", "model"], capture=True).strip()
        require(model == EXPECTED_MODELS[("cm311-3", None)],
                f"unexpected DTB model: {model}")
        bootargs = run(["fdtget", "-t", "s", path, "/chosen", "bootargs"], capture=True).strip()
        require("root=PARTLABEL=rootfs" in bootargs.split(),
                "CM311-3 DTB bootargs must select root=PARTLABEL=rootfs")
        require(not any(arg.startswith("rdinit=") or arg == "maxcpus=1" for arg in bootargs.split()),
                "RAM diagnostics found in CM311-3 DTB")
        return "mso9385"
    soc = "hi3798mv310" if board in MV310_BOARDS else "hi3798cv200"
    require("hisilicon," + soc in compatibles, f"DTB SoC mismatch for {board}")
    expected = ("fiberhome,hg680-" + board[-2:]) if board in MV310_BOARDS else "dvbip," + board
    alternatives = {expected}
    if board not in MV310_BOARDS:
        alternatives.add("hisilicon,hi3798cv200-ip" + board)
    require(bool(alternatives.intersection(compatibles)), f"DTB board mismatch for {board}")
    if board == "1004" and variant is not None:
        require(variant in DTBS_1004, f"unknown 1004 variant: {variant}")
        require(("dvbip,1004-r858" in compatibles) == (variant == "r858"),
                f"DTB RF variant mismatch for {variant}")
    model = run(["fdtget", "-t", "s", path, "/", "model"], capture=True).strip()
    expected_model = EXPECTED_MODELS.get((board, variant if board == "1004" else None))
    if expected_model is not None:
        require(model == expected_model, f"unexpected DTB model: {model} (expected {expected_model})")
    bootargs = run(["fdtget", "-t", "s", path, "/chosen", "bootargs"], capture=True).strip()
    if board == "hg680ka":
        require(bootargs == HG680KA_BOOTARGS, "HG680-KA flashboot bootargs mismatch")
    elif board == "hg680kb":
        require(bootargs == HG680KB_BOOTARGS, "HG680-KB flashboot bootargs mismatch")
    else:
        root = "6" if board == "1004" else "5"
        require(f"root=/dev/mmcblk0p{root}" in bootargs.split(), "DTB root partition mismatch")
        require(f"dvbip.model={board}" in bootargs.split(), "DTB bootargs board mismatch")
    require(not any(arg.startswith("rdinit=") or arg == "maxcpus=1" for arg in bootargs.split()),
            "RAM diagnostics found in flashboot DTB")
    return soc


def validate_image(path: Path, *, max_runtime_size: int) -> None:
    with path.open("rb") as stream:
        header = stream.read(64)
    require(len(header) == 64 and header[56:60] == b"ARM\x64", "not an ARM64 Linux Image")
    text_offset, image_size, flags = struct.unpack_from("<QQQ", header, 8)
    require(text_offset == 0, "0x02000000 boot address requires TEXT_OFFSET=0")
    require(not flags & 1, "big-endian ARM64 Image is unsupported")
    # The header covers BSS as well as file-backed code/data.
    require(0 < image_size <= max_runtime_size, "Image runtime footprint overlaps reserved boot memory")
    require(64 <= path.stat().st_size <= image_size, "invalid ARM64 Image file size")


def cvpm_enabled(dtb: Path) -> bool:
    result = subprocess.run(
        ["fdtget", "-t", "s", str(dtb), "/standby-controller", "compatible"],
        env=ENV, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    require(result.returncode == 0 or "FDT_ERR_NOTFOUND" in result.stderr,
            f"cannot inspect standby controller: {result.stderr.strip()}")
    return result.returncode == 0 and result.stdout.strip() == "hisilicon,hi3798cv200-pm"


def cvpm_suspend_enabled(dtb: Path) -> bool:
    if not cvpm_enabled(dtb):
        return False
    properties = run(["fdtget", "-p", dtb, "/standby-controller"], capture=True).split()
    return "hisilicon,suspend-disabled" not in properties


def dtb_reserved_size(dtb: Path, node: str, expected_addr: int) -> int:
    cells = [int(word, 0) for word in run(
        ["fdtget", "-t", "u", dtb, node, "reg"],
        capture=True).split()]
    require(len(cells) == 4 and ((cells[0] << 32) | cells[1]) == expected_addr,
            f"DTB {node} reservation address mismatch")
    return (cells[2] << 32) | cells[3]


def dtb_smp_firmware_size(dtb: Path, board: str = "1001") -> int:
    node = ("/reserved-memory/handoff@11000000" if board in MV310_BOARDS
            else "/reserved-memory/smp-firmware@11000000")
    return dtb_reserved_size(dtb, node, 0x11000000)


def patch_mv310_tfa_dtb(dtb: Path) -> None:
    """Switch generated HG680-KA DTB copy from spin-table to PSCI 1.1 + 256 KiB BL31."""
    run(["fdtput", "-t", "u", dtb, "/reserved-memory/handoff@11000000", "reg",
         "0", str(0x11000000), "0", str(TFA_BL31_WINDOW)])
    for cpu in range(4):
        node = f"/cpus/cpu@{cpu}"
        run(["fdtput", "-t", "s", dtb, node, "enable-method", "psci"])
        subprocess.run(["fdtput", "-d", str(dtb), node, "cpu-release-addr"],
                       env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run(["fdtput", "-p", "-c", dtb, "/psci"])
    run(["fdtput", "-t", "s", dtb, "/psci", "compatible", "arm,psci-1.0"])
    run(["fdtput", "-t", "s", dtb, "/psci", "method", "smc"])


def locate_tfa_dir(workspace: Path, explicit: Path | None,
                   plats: tuple[str, ...] = ("dvbip",)) -> Path | None:
    def has_all(root: Path) -> bool:
        return all((root / f"plat/hisilicon/{plat}/platform.mk").is_file() for plat in plats)

    if explicit is not None:
        resolved = explicit.expanduser().resolve()
        missing = [p for p in plats if not (resolved / f"plat/hisilicon/{p}/platform.mk").is_file()]
        require(not missing, f"TF-A directory lacks plat/hisilicon/{','.join(missing)}: {resolved}")
        return resolved
    for candidate in (workspace / "tf-a",
                      workspace / "trusted-firmware-a",
                      workspace.parent / "trusted-firmware-a"):
        if has_all(candidate):
            return candidate
    return None


def build_tfa_bl31(tfa_dir: Path, directory: Path, board: str, jobs: int,
                   c51: bytes | None, deep_pm: bool) -> Path:
    plat = TFA_PLAT_FOR_BOARD[board]
    tfa_build = output_directory(directory / "tfa-build", directory)
    make_args: list[object] = [
        "make", "--no-print-directory", "-C", tfa_dir,
        f"BUILD_BASE={tfa_build}",
        "CROSS_COMPILE=aarch64-linux-gnu-",
        f"PLAT={plat}",
        "DEBUG=0", "LOG_LEVEL=20", f"-j{jobs}",
    ]
    if plat == "dvbip":
        make_args.extend((
            f"DVBIP_CVPM={1 if deep_pm else 0}",
            f"DVBIP_PRE_SMP_APLL_1200={1 if board == '1002' else 0}",
        ))
        if deep_pm:
            require(c51 is not None, "TF-A CVPM build requires validated C51 firmware")
            cvpm_in = directory / "cvpm-input"
            inside(cvpm_in, directory)
            if cvpm_in.exists():
                shutil.rmtree(cvpm_in)
            c51_raw = output_file(directory / "c51.bin", directory)
            c51_raw.write_bytes(c51)
            run([sys.executable, tfa_dir / "plat/hisilicon/dvbip/prepare-cvpm.py",
                 "--c51-firmware", c51_raw, "--output", cvpm_in])
            make_args.append(f"DVBIP_CVPM_INPUT={cvpm_in}")
    make_args.append("bl31")
    run(make_args)
    bl31_bin = tfa_build / plat / "release/bl31.bin"
    require(bl31_bin.is_file(), f"TF-A did not produce {bl31_bin}")
    window = CM311_BL31_WINDOW if plat == "gk6323v100c" else TFA_BL31_WINDOW
    require(0 < bl31_bin.stat().st_size <= window,
            f"TF-A bl31.bin ({plat}) exceeds reserved {window // 1024} KiB window")
    out_name = "bl31.bin" if plat == "gk6323v100c" else "arm64-entry.bin"
    entry_bin = output_file(directory / out_name, directory)
    shutil.copyfile(bl31_bin, entry_bin)
    return entry_bin


def read_c51_firmware(path: Path) -> bytes:
    try:
        data = path.read_bytes()
    except OSError as error:
        raise RuntimeError(
            f"Cannot read the C51 input. Restore {CV200_C51_DEFAULT} or pass "
            "--c51-firmware with an authorized raw binary or BSP output_ca_release.txt. "
            "No firmware will be downloaded. "
            "PM will not be disabled automatically.") from error
    if data.lstrip().startswith(b"0x"):
        require(not re.sub(rb"0x[0-9a-fA-F]{8}|[\s,]", b"", data),
                "C51 word array must contain only 32-bit hexadecimal words and separators")
        data = b"".join(struct.pack("<I", int(word, 16))
                        for word in re.findall(rb"0x[0-9a-fA-F]{8}", data))
    require(len(data) == CV200_C51_BYTES,
            f"C51 image must be {CV200_C51_BYTES} bytes, got {len(data)}; PM was not built")
    digest = hashlib.sha256(data).hexdigest()
    require(digest == CV200_C51_SHA256,
            f"C51 SHA256 mismatch: expected {CV200_C51_SHA256}, got {digest}; PM was not built")
    return data


def build_cvpm(boot: Path, directory: Path, defines: list[str], c51: bytes) -> None:
    include = output_file(directory / "hi3798cv200-pm-c51.inc", directory)
    words = struct.unpack(f"<{len(c51) // 4}I", c51)
    include.write_text("".join(
        ",".join(f"0x{word:08x}" for word in words[n:n + 8]) + ",\n"
        for n in range(0, len(words), 8)))
    bridge = directory / "hi3798cv200-pm-bridge"
    run(["clang", "--target=armv7a-linux-gnueabi", "-c", "-o", bridge.with_suffix(".o"),
         boot / "hi3798cv200-pm-bridge.S"])
    run(["ld.lld", "-m", "armelf_linux_eabi", "--build-id=none", "-Ttext=0", "-e", "_start",
         "-o", bridge.with_suffix(".elf"), bridge.with_suffix(".o")])
    bridge_bin = bridge.with_suffix(".bin")
    run(["llvm-objcopy", "-O", "binary", bridge.with_suffix(".elf"), bridge_bin])
    require(bridge_bin.stat().st_size <= 256, "A32 warm bridge exceeds reviewed bound")
    flags = ["--target=aarch64-linux-gnu", "-march=armv8-a", "-mgeneral-regs-only",
             "-ffreestanding", "-fno-builtin", "-fno-stack-protector", "-fno-pic",
             "-fno-unwind-tables", "-fno-asynchronous-unwind-tables", "-Os", *defines,
             f"-DDVBIP_PM_BRIDGE_PATH={json.dumps(str(bridge_bin))}",
             f"-DDVBIP_PM_C51_PATH={json.dumps(str(include))}"]
    objects = []
    for source, name in (("hi3798cv200-arm64-linux-entry.S", "arm64-entry.o"),
                         ("hi3798cv200-pm.c", "hi3798cv200-pm.o")):
        obj = output_file(directory / name, directory)
        run(["clang", *flags, "-c", "-o", obj, boot / source])
        objects.append(obj)
    elf = output_file(directory / "arm64-entry.elf", directory)
    run(["ld.lld", "-m", "aarch64elf", "--build-id=none", "-T", boot / "hi3798cv200-pm.lds",
         f"-Map={directory / 'arm64-entry.map'}", "-o", elf, *objects])
    run(["llvm-objcopy", "-O", "binary", elf, directory / "arm64-entry.bin"])


def build_bundle(image: Path, dtb: Path, board: str, directory: Path, boot: Path,
                 c51: bytes | None = None, *, el3: str = "legacy",
                 tfa_dir: Path | None = None, jobs: int = 1) -> tuple[Path, list[str]]:
    flags = ["-DHISTB_HI3798MV310=1"] if board in MV310_BOARDS else []
    if board == "1002":
        flags.append("-DDVBIP_IP1002_PRE_SMP_APLL_1200=1")
    deep_pm = cvpm_enabled(dtb)
    if deep_pm:
        require(board in CV200_BOARDS,
                "CVPM firmware requires a DVBIP Hi3798CV200 board")
        flags.append("-DHISTB_CV200_DEEP_PM=1")
    use_tfa = el3 == "tfa" and board in (*CV200_BOARDS, *MV310_BOARDS)
    if use_tfa:
        require(tfa_dir is not None,
                "TF-A BL31 build requires workspace/tf-a (or pass --tfa-dir or --el3 legacy)")
        require(dtb_smp_firmware_size(dtb, board) >= TFA_BL31_WINDOW,
                f"DTB @11000000 reservation must be at least {TFA_BL31_WINDOW:#x} bytes for TF-A BL31")
        flags.append("-DHISTB_TFA_BL31=1")
    # Deliberately no RAM diagnostic, extended snapshot, or initramfs options.
    entry_object = directory / "arm64-entry.o"
    entry_elf = directory / "arm64-entry.elf"
    entry_bin = directory / "arm64-entry.bin"
    bundle_object = directory / "bundle.o"
    bundle_elf = directory / "bundle.elf"
    bundle_bin = directory / "bundle.bin"
    for name in (entry_object, entry_elf, entry_bin, bundle_object, bundle_elf,
                 bundle_bin, directory / "bundle.map", directory / "build-flags.txt"):
        output_file(name, directory)
    if use_tfa:
        build_tfa_bl31(tfa_dir, directory, board, jobs, c51, deep_pm)
        max_entry = TFA_BL31_WINDOW
    elif deep_pm:
        require(c51 is not None, "CV200 PM handoff requires validated C51 firmware")
        build_cvpm(boot, directory, flags, c51)
        max_entry = 53248
    else:
        run(["clang", "--target=aarch64-linux-gnu", *flags, "-c", "-o", entry_object,
             boot / "hi3798cv200-arm64-linux-entry.S"])
        run(["ld.lld", "-m", "aarch64elf", "--build-id=none", "-Ttext=0x11000000", "-e", "_start",
             "-o", entry_elf, entry_object])
        run(["llvm-objcopy", "-O", "binary", entry_elf, entry_bin])
        max_entry = 53248
    require(0 < entry_bin.stat().st_size <= max_entry, "entry stub overlaps reserved boot window")
    require(0 < dtb.stat().st_size <= 16 * MIB, "DTB overlaps entry stub")
    defines = [f"-D{name}={json.dumps(str(path))}" for name, path in
               (("ARM64_ENTRY_BIN", entry_bin), ("ARM64_DTB_BIN", dtb), ("ARM64_IMAGE_BIN", image))]
    run(["clang", "--target=armv7a-linux-gnueabi", *flags, "-c", "-x", "assembler-with-cpp",
         *defines, "-o", bundle_object, boot / "hi3798cv200-arm32-to-arm64-bundle.S"])
    run(["ld.lld", "-m", "armelf_linux_eabi", "--build-id=none", "-Ttext=0x12000000", "-e", "_start",
         f"-Map={directory / 'bundle.map'}", "-o", bundle_elf, bundle_object])
    run(["llvm-objcopy", "-O", "binary", bundle_elf, bundle_bin])
    require(0 < bundle_bin.stat().st_size <= (64 if board in MV310_BOARDS else 16) * MIB,
            "bundle exceeds its load window")
    (directory / "build-flags.txt").write_text("".join(flag + "\n" for flag in flags))
    return bundle_bin, flags


def build_cm311_bundle(bl31: Path, dtb: Path, image: Path, directory: Path, boot: Path) -> Path:
    bundle_object = output_file(directory / "cm311-bundle.o", directory)
    bundle_elf = output_file(directory / "cm311-bundle.elf", directory)
    bundle_bin = output_file(directory / "cm311-bundle.bin", directory)
    output_file(directory / "cm311-bundle.map", directory)
    defines = [f"-D{name}={json.dumps(str(path))}" for name, path in
               (("ARM64_BL31_BIN", bl31), ("ARM64_DTB_BIN", dtb), ("ARM64_IMAGE_BIN", image))]
    run(["clang", "--target=armv7a-linux-gnueabi", "-c", "-x", "assembler-with-cpp",
         *defines, "-o", bundle_object, boot / "gk6323v100c-arm32-to-arm64-bundle.S"])
    run(["ld.lld", "-m", "armelf_linux_eabi", "--build-id=none", "-Ttext=0x12000000", "-e", "_start",
         f"-Map={directory / 'cm311-bundle.map'}", "-o", bundle_elf, bundle_object])
    run(["llvm-objcopy", "-O", "binary", bundle_elf, bundle_bin])
    require(0 < bundle_bin.stat().st_size <= 32 * MIB, "CM311-5S bundle exceeds load window")
    return bundle_bin


def make_uimage(payload: bytes, release: str, *, load_address: int, architecture: int,
                compression: int = 1, os_id: int = 5, kind: int = 2) -> bytes:
    body = gzip.compress(payload, compresslevel=9, mtime=0) if compression == 1 else payload
    name = ("Linux-" + release).encode("ascii")[:32].ljust(32, b"\0")
    header = struct.pack(">7I4B32s", 0x27051956, 0, 0, len(body), load_address, load_address,
                         zlib.crc32(body) & 0xffffffff, os_id, architecture, kind, compression, name)
    header = header[:4] + struct.pack(">I", zlib.crc32(header) & 0xffffffff) + header[8:]
    return header + body


def validate_uimage(data: bytes, payload: bytes, release: str, *,
                    load_address: int, architecture: int, compression: int = 1,
                    os_id: int = 5, kind: int = 2) -> None:
    require(len(data) >= 64, "truncated uImage header")
    fields = struct.unpack(">7I4B32s", data[:64])
    magic, header_crc, _stamp, size, load, entry, data_crc, got_os, arch, got_kind, comp, name = fields
    header = data[:4] + b"\0" * 4 + data[8:64]
    require(magic == 0x27051956 and zlib.crc32(header) & 0xffffffff == header_crc,
            "uImage header CRC mismatch")
    require(size == len(data) - 64 and zlib.crc32(data[64:]) & 0xffffffff == data_crc,
            "uImage data size/CRC mismatch")
    require((load, entry, got_os, arch, got_kind, comp) == (load_address, load_address, os_id, architecture, kind, compression),
            "uImage execution metadata mismatch")
    require(name.rstrip(b"\0") == ("Linux-" + release).encode("ascii")[:32], "uImage name mismatch")
    decoded = gzip.decompress(data[64:]) if compression == 1 else data[64:]
    require(decoded == payload, "uImage payload mismatch")


def android_template(size: int, offset: int) -> bytearray:
    data = bytearray(size)
    struct.pack_into("<8s10I", data, offset, b"ANDROID!", 0, 0x03008000, 0, 0x04000000,
                     0, 0, 0x03000100, 0x4000, 0, 0)
    return data


def package_container(board: str, directory: Path, uimage: bytes) -> tuple[str, str]:
    if board in ("1001", "1006", "1002"):
        compact = board == "1002"
        size, header_offset, payload_offset = (16 * MIB, ANDROID_OFFSET, UIMAGE_OFFSET) if compact else (10 * MIB, 0, 0x4000)
        name = "kernel.p4.img" if compact else "trustedcore.img"
        require(len(uimage) <= size - payload_offset, f"uImage exceeds {name} capacity")
        # Generated template: no vendor partition or original image is read.
        data = android_template(size, header_offset)
        struct.pack_into("<I", data, header_offset + 8, len(uimage))
        data[payload_offset:payload_offset + len(uimage)] = uimage
        identity = hashlib.sha1(uimage + struct.pack("<III", len(uimage), 0, 0) + (b"\0" * 4 if compact else b"")).digest()
        data[header_offset + 576:header_offset + 596] = identity
        require(data[header_offset:header_offset + 8] == b"ANDROID!", "Android container magic mismatch")
        require(struct.unpack_from("<I", data, header_offset + 8)[0] == len(uimage), "Android kernel size mismatch")
        require(data[header_offset + 576:header_offset + 596] == identity, "Android container ID mismatch")
        kind = "generated compact Android/uImage" if compact else "trustedcore Android/uImage"
    else:
        size = (16 if board in MV310_BOARDS else 11) * MIB
        name = "kernel.img" if board in MV310_BOARDS else "recovery.img"
        payload_offset = 0
        require(len(uimage) <= size, f"uImage exceeds {name} capacity")
        data = bytearray(size)
        data[:len(uimage)] = uimage
        require(data[:4] == b"\x27\x05\x19\x56", "legacy container magic mismatch")
        kind = "zero-padded legacy ARM uImage"
    require(len(data) == size, f"wrong fixed container size for {name}")
    require(data[payload_offset:payload_offset + len(uimage)] == uimage, "container payload mismatch")
    require(not any(data[payload_offset + len(uimage):]), "container trailing padding is not zero")
    output_file(directory / name, directory).write_bytes(data)
    return name, kind


def stage_modules(make: list[object], stage: Path, out: Path, release: str, destination: Path,
                  *, board: str = "", mt7668_dir: Path | None = None, jobs: int = 1) -> int:
    run([*make, "modules_install", f"INSTALL_MOD_PATH={stage}", "INSTALL_MOD_STRIP=", "DEPMOD=depmod"])
    if board == "hg680ka":
        require(mt7668_dir is not None and mt7668_dir.is_dir() and (mt7668_dir / "Makefile").is_file(),
                f"HG680-KA requires out-of-tree mt7668 driver directory (missing: {mt7668_dir})")
        kernel_src = Path(make[make.index("-C") + 1])
        prefix_maps = []
        for src_p, dst_p in (
            (kernel_src, "."),
            (kernel_src.resolve(), "."),
            (mt7668_dir, "mt7668"),
            (mt7668_dir.resolve(), "mt7668"),
            (out, "."),
        ):
            prefix_maps.append(f"-ffile-prefix-map={src_p}={dst_p}")
            prefix_maps.append(f"-fmacro-prefix-map={src_p}={dst_p}")
        kcflags = " ".join(dict.fromkeys(prefix_maps))
        run([*make, f"-j{jobs}", f"M={mt7668_dir}", f"KCFLAGS={kcflags}", "clean"])
        run([*make, f"-j{jobs}", f"M={mt7668_dir}", f"KCFLAGS={kcflags}", "modules"])
        run([*make, f"M={mt7668_dir}", f"KCFLAGS={kcflags}", "modules_install",
             f"INSTALL_MOD_PATH={stage}", "INSTALL_MOD_STRIP=", "DEPMOD=depmod"])
    modules = stage / "lib/modules"
    require(modules.is_dir() and not modules.is_symlink(), "missing module staging directory")
    require(sorted(path.name for path in modules.iterdir()) == [release], "staging contains a foreign module release")
    release_dir = modules / release
    require(not release_dir.is_symlink(), "module release directory is a symlink")
    for name in ("build", "source"):
        link = release_dir / name
        if link.is_symlink():
            link.unlink()
        else:
            require(not link.exists(), f"unexpected non-symlink module {name} path")
    count = 0
    found_mt7668 = False
    for path in sorted(stage.rglob("*")):
        if path.is_symlink():
            require(not Path(os.readlink(path)).is_absolute(), f"absolute module symlink: {path}")
            inside(path, stage)
        elif path.is_file():
            require(path.is_relative_to(release_dir), f"non-module payload in staging: {path}")
            if ".ko" in path.name:
                # modinfo reads plain and distribution-supported compressed modules.
                vermagic = run(["modinfo", "-F", "vermagic", path], capture=True).split()
                require(vermagic and vermagic[0] == release and "aarch64" in vermagic,
                        f"module vermagic/architecture mismatch: {path}")
                require("modversions" in vermagic and "SMP" in vermagic,
                        f"module configuration ABI mismatch: {path}")
                if path.name == "wlan_mt7668.ko":
                    found_mt7668 = True
                count += 1
    require(count > 0, "no kernel modules were installed")
    if board == "hg680ka":
        require(found_mt7668, "HG680-KA build missing mandatory out-of-tree wlan_mt7668.ko")
    require((out / "Module.symvers").stat().st_size > 0, "missing module symbol CRC manifest")
    run(["depmod", "-b", stage, "-F", out / "System.map", release])
    with destination.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as archive:
                for path in sorted(stage.rglob("*")):
                    info = archive.gettarinfo(str(path), arcname=path.relative_to(stage).as_posix())
                    info.uid = info.gid = info.mtime = 0
                    info.uname = info.gname = ""
                    if info.isfile():
                        with path.open("rb") as stream:
                            archive.addfile(info, stream)
                    else:
                        archive.addfile(info)
    return count


def clean_1004_outputs(directory: Path, selected: list[str]) -> None:
    """Remove only known generated aliases/deselected variants, never O= objects."""
    for name in ("recovery.img", "kernel.uImage", "bundle.bin", *DTBS_1004.values()):
        output_file(directory / name, directory).unlink(missing_ok=True)
    obsolete = [directory / "handoff"]
    variants = directory / "variants"
    inside(variants, directory)
    require(not variants.is_symlink(), "variant output directory must not be a symlink")
    require(not variants.exists() or variants.is_dir(), "variant output path is not a directory")
    obsolete.extend(variants / variant for variant in DTBS_1004 if variant not in selected)
    for path in obsolete:
        inside(path, directory)
        require(not path.is_symlink(), f"generated output directory must not be a symlink: {path}")
        if path.exists():
            require(path.is_dir(), f"generated output path is not a directory: {path}")
            shutil.rmtree(path)


def build_board(workspace: Path, kernel: Path, board: str, jobs: int,
                c51_firmware: bytes | None, variant_1004: str = "all", *,
                c51_bundled: bool = False, el3: str = "tfa",
                tfa_dir: Path | None = None,
                mv310_tfa: bool = False, cm311_5s_tfa: bool = False) -> None:
    directory = output_directory(workspace / "out/kernel" / board, workspace / "out")
    out = output_directory(directory / "build", directory)
    cm311 = board == "cm311-5s"
    mso9385 = board == "cm311-3"
    native_uboot = cm311 or mso9385
    variants = ([*DTBS_1004] if variant_1004 == "all" else [variant_1004]) if board == "1004" else []
    require(all(variant in DTBS_1004 for variant in variants), "unknown 1004 variant")
    if board == "1004":
        clean_1004_outputs(directory, variants)
    elif not native_uboot:
        output_directory(directory / "handoff", directory)
    stage = directory / "modules"
    inside(stage, directory)
    require(not stage.is_symlink(), "module staging directory must not be a symlink")
    # Only the current board's generated staging is reset. Preserve O= objects.
    if stage.exists():
        require(stage.is_dir(), "module staging path is not a directory")
        shutil.rmtree(stage)
    stage.mkdir()
    for name in ("SHA256SUMS", "metadata.json"):
        output_file(directory / name, directory).unlink(missing_ok=True)
    ec = board in MV310_BOARDS
    config_dir = kernel / "arch/arm64/configs"
    if cm311:
        expected_prefix = "-cm311-5s"
        base = config_dir / "cm311_5s_defconfig"
        fragment = None
        dtb_vendor = "goke"
        dtb_names = {"": "gk6323v100c-cm311-5s.dtb"}
    elif mso9385:
        expected_prefix = "-cm311-3"
        base = config_dir / "cm311_3_mso9385_defconfig"
        fragment = None
        dtb_vendor = "mstar"
        dtb_names = {"": "mstar-mso9385-cm311-3.dtb"}
    else:
        expected_prefix = f"-{board}-mv310" if ec else "-dvbip-" + board
        base = config_dir / ("hi3798mv310_defconfig" if ec else "hi3798cv200_defconfig")
        fragment = config_dir / (f"{board}_defconfig" if ec else f"dvbip_{board}_defconfig")
        dtb_vendor = "hisilicon"
        dtb_names = {variant: DTBS_1004[variant] for variant in variants} if board == "1004" else {
            "": f"hi3798mv310-{board}.dtb" if ec else f"hi3798cv200-dvbip-{board}.dtb",
        }
    dts_dir = Path("arch/arm64/boot/dts") / dtb_vendor
    inputs = [kernel / "Makefile", base]
    inputs.extend(kernel / dts_dir / (name[:-4] + ".dts") for name in dtb_names.values())
    if fragment:
        inputs.append(fragment)
    for path in inputs:
        inside(path, kernel)
        require(path.is_file(), f"missing kernel input: {path}")
    # The board defconfig or fragment owns its production ABI suffix.
    configured_suffix = read_config(fragment or base).get("CONFIG_LOCALVERSION")
    suffix = json.loads(configured_suffix) if configured_suffix is not None else expected_prefix
    require(isinstance(suffix, str) and
            re.fullmatch(re.escape(expected_prefix) + r"(?:-[A-Za-z0-9][A-Za-z0-9._+-]*)?", suffix),
            f"LOCALVERSION does not identify board {board}: {suffix!r}")
    make = make_command(kernel, out)
    version = run([*make, "-s", "kernelversion"], capture=True).strip()
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+_-]*", version) is not None,
            f"unexpected kernel source version: {version!r}")
    require(len(version + suffix) < 64, "kernel release exceeds module ABI name limit")
    run([*make, base.name])
    if fragment:
        run(["sh", kernel / "scripts/kconfig/merge_config.sh", "-m", "-O", out, out / ".config", fragment])
    config_args: list[object] = [kernel / "scripts/config", "--file", out / ".config",
        "--set-str", "LOCALVERSION", suffix, "--disable", "LOCALVERSION_AUTO",
        "--enable", "MODULES", "--enable", "MODULE_UNLOAD", "--enable", "MODVERSIONS",
        "--set-str", "INITRAMFS_SOURCE", "", "--set-str", "EXTRA_FIRMWARE", "",
        "--disable", "HI3798MV310_IRQ_PROBE"]
    if ec:
        config_args += ["--enable", "HISILICON_FESTA_PHY", "--enable", "FHANDLE",
                        "--enable", "AUTOFS_FS", "--enable", "SECCOMP"]
    if native_uboot:
        # Keep plain .ko modules for direct rootfs/per-unit staging.
        config_args += ["--disable", "MODULE_COMPRESS"]
    run(config_args)
    run([*make, "olddefconfig"])
    validate_config(out / ".config", suffix, ec)
    run([*make, f"-j{jobs}", "prepare"])
    release = run([*make, "-s", "kernelrelease"], capture=True).strip()
    require(release == version + suffix, f"unexpected board kernel release: {release!r}")
    use_mv310_tfa = ec and (el3 == "tfa" or mv310_tfa)
    use_cm311_tfa = cm311 and (el3 == "tfa" or cm311_5s_tfa)
    # Resolve every selected DTB's PM requirements before compiling the one
    # shared Image/module set. Each handoff is still paired with its own DTB.
    dtbs = {}
    soc = ""
    for variant, dtb_name in dtb_names.items():
        run([*make, f"-j{jobs}", f"{dtb_vendor}/{dtb_name}"])
        dtb = out / dts_dir / dtb_name
        # Change only the generated DTB, never the source DTS or any rootfs.
        if ec:
            mv310_bootargs = HG680KA_BOOTARGS if board == "hg680ka" else HG680KB_BOOTARGS
            run(["fdtput", "-t", "s", dtb, "/chosen", "bootargs", mv310_bootargs])
            if use_mv310_tfa:
                patch_mv310_tfa_dtb(dtb)
        elif cm311:
            run(["fdtput", "-t", "s", dtb, "/chosen", "bootargs", CM311_5S_BOOTARGS])
        soc = validate_dtb(dtb, board, variant or None)
        dtbs[variant] = dtb
    needs_c51 = not native_uboot and any(cvpm_enabled(dtb) for dtb in dtbs.values())
    require(not needs_c51 or c51_firmware is not None,
            "CVPM DTB requires the bundled C51 or an input via --c51-firmware")
    c51 = c51_firmware if needs_c51 else None
    run([*make, f"-j{jobs}", "Image", "modules"])
    image = out / "arch/arm64/boot/Image"
    validate_image(image, max_runtime_size=(CM311_BL31 - CM311_LOAD if cm311
                                            else 0x10000000 - 0x02000000))
    for source, name in ((image, "Image"), (out / ".config", "kernel.config"),
                         (out / "Module.symvers", "Module.symvers")):
        shutil.copyfile(source, output_file(directory / name, directory))
    boot = workspace / "scripts/boot"
    names = ["Image", "kernel.config", "Module.symvers", "modules.tar.gz", "metadata.json"]
    variant_metadata = {}
    all_flags = set()
    use_tfa = ((board in CV200_BOARDS and el3 == "tfa") or
               use_mv310_tfa or use_cm311_tfa)
    board_el3 = "tfa" if use_tfa else "legacy"
    cm311_bl31_path: Path | None = None
    cm311_bundle_uimage_path: Path | None = None
    if cm311 and use_tfa:
        require(tfa_dir is not None,
                "CM311-5S TF-A BL31 build requires workspace/tf-a (or pass --tfa-dir or --el3 legacy)")
        tfa_work = output_directory(directory / "handoff", directory)
        built_bl31 = build_tfa_bl31(tfa_dir, tfa_work, board, jobs, None, False)
        cm311_bl31_path = output_file(directory / "bl31.bin", directory)
        shutil.copyfile(built_bl31, cm311_bl31_path)
        names.append("bl31.bin")
    for variant, dtb in dtbs.items():
        destination = output_directory(directory / "variants" / variant, directory) if variant else directory
        names.extend((destination / name).relative_to(directory).as_posix()
                     for name in (dtb.name, "kernel.uImage"))
        shutil.copyfile(dtb, output_file(destination / dtb.name, destination))
        if cm311:
            require(image.stat().st_size <= 32 * MIB, "Image exceeds CM311-5S bootm decompression limit")
            payload = image.read_bytes()
            load_address, architecture, compression = CM311_LOAD, 22, 1  # U-Boot IH_ARCH_ARM64, gzip
        elif mso9385:
            payload = image.read_bytes()
            load_address, architecture, compression = MSO9385_LOAD, 2, 0  # MBoot IH_ARCH_ARM, uncompressed
        else:
            handoff = output_directory(destination / "handoff", destination)
            bundle, flags = build_bundle(image, dtb, board, handoff, boot, c51,
                                         el3=board_el3, tfa_dir=tfa_dir, jobs=jobs)
            all_flags.update(flags)
            payload = bundle.read_bytes()
            shutil.copyfile(bundle, output_file(destination / "bundle.bin", destination))
            load_address, architecture, compression = 0x12000000, 2, 1  # U-Boot IH_ARCH_ARM, gzip
        uimage = make_uimage(payload, release, load_address=load_address,
                             architecture=architecture, compression=compression)
        validate_uimage(uimage, payload, release, load_address=load_address,
                        architecture=architecture, compression=compression)
        if cm311:
            require(len(uimage) <= CM311_UIMAGE_MAX, "uImage exceeds CM311-5S compact p4 capacity")
        uimage_path = output_file(destination / "kernel.uImage", destination)
        uimage_path.write_bytes(uimage)
        run(["dumpimage", "-l", uimage_path], capture=True)
        if cm311:
            container, kind = uimage_path.name, "gzip legacy ARM64 uImage"
            if cm311_bl31_path is not None:
                tfa_work = output_directory(directory / "handoff", directory)
                cm311_bundle = build_cm311_bundle(cm311_bl31_path, dtb, image, tfa_work, boot)
                bundle_payload = cm311_bundle.read_bytes()
                bundle_uimage = make_uimage(bundle_payload, release, load_address=0x12000000,
                                            architecture=2, compression=1, os_id=17, kind=1)
                validate_uimage(bundle_uimage, bundle_payload, release, load_address=0x12000000,
                                architecture=2, compression=1, os_id=17, kind=1)
                require(len(bundle_uimage) <= 16 * MIB, "CM311-5S standalone bundle exceeds 16 MiB p4 partition")
                cm311_bundle_uimage_path = output_file(destination / "kernel-bundle.uImage", destination)
                cm311_bundle_uimage_path.write_bytes(bundle_uimage)
                run(["dumpimage", "-l", cm311_bundle_uimage_path], capture=True)
                names.append(cm311_bundle_uimage_path.relative_to(directory).as_posix())
        elif mso9385:
            dtb_bytes = dtb.read_bytes()
            uimage_dtb = uimage + dtb_bytes
            output_file(destination / "uImage-emmc-dtb", destination).write_bytes(uimage_dtb)
            # Prefix 512 zero bytes so MBoot do_BootKL skips cleanly while
            # bootcmd loads the boot partition to 0x24D00000 and runs bootm 0x24D00200.
            boot_img = bytes(512) + uimage_dtb
            require(len(boot_img) <= MSO9385_BOOT_MAX,
                    f"MSO9385 boot.img exceeds 24 MiB MBoot read window ({len(boot_img)} bytes)")
            output_file(destination / "boot.img", destination).write_bytes(boot_img)
            container, kind = "boot.img", "MBoot 512B-prefixed ARM uImage + appended FDT"
            names.extend((destination / name).relative_to(directory).as_posix()
                         for name in ("uImage-emmc-dtb", "boot.img"))
        else:
            container, kind = package_container(board, destination, uimage)
            names.extend((destination / name).relative_to(directory).as_posix()
                         for name in ("bundle.bin", container))
        details = {
            "dtb": (destination / dtb.name).relative_to(directory).as_posix(),
            "container": (destination / container).relative_to(directory).as_posix(),
            "container_size": (destination / container).stat().st_size,
            "container_format": kind,
        }
        if not native_uboot:
            details.update({"handoff_flags": flags, "system_suspend_enabled": cvpm_suspend_enabled(dtb)})
        if variant:
            details.update({"dtb_sha256": sha256(destination / dtb.name),
                            "container_sha256": sha256(destination / container)})
            variant_metadata[variant] = details
    mt7668_dir = workspace / "drivers-ext/mt7668"
    if not mt7668_dir.is_dir():
        alt = workspace.parent / "mt7668"
        if alt.is_dir():
            mt7668_dir = alt
    module_count = stage_modules(make, stage, out, release, output_file(directory / "modules.tar.gz", directory),
                                 board=board, mt7668_dir=mt7668_dir, jobs=jobs)
    if not native_uboot:
        inputs.append(boot / "hi3798cv200-arm32-to-arm64-bundle.S")
        if not use_tfa:
            inputs.append(boot / "hi3798cv200-arm64-linux-entry.S")
            if c51 is not None:
                inputs.extend(boot / name for name in (
                    "hi3798cv200-pm.c", "hi3798cv200-pm.h", "hi3798cv200-pm.lds",
                    "hi3798cv200-pm-monitor.S", "hi3798cv200-pm-bridge.S"))
    elif cm311 and use_tfa:
        inputs.append(boot / "gk6323v100c-arm32-to-arm64-bundle.S")
    inputs.append(Path(__file__).resolve())
    update_tpl = "update-cm311-5s.sh.in" if cm311 else "update-cm311-3.sh.in" if mso9385 else "update.sh.in"
    inputs.extend(Path(__file__).with_name(name) for name in ("updates.py", update_tpl))
    source_hashes = {path.relative_to(workspace).as_posix(): sha256(path) for path in inputs}
    if use_tfa and tfa_dir is not None:
        for rel in tfa_plat_sources(board):
            tfa_file = tfa_dir / rel
            require(tfa_file.is_file(), f"missing TF-A platform input: {tfa_file}")
            source_hashes["tf-a/" + rel] = sha256(tfa_file)
    toolchain_tools = ["clang", "ld.lld", "gcc", "make"]
    if use_tfa:
        toolchain_tools.append("aarch64-linux-gnu-gcc")
    metadata = {
        "board": board, "soc": soc, "kernel_source": "kernel", "kernel_version": version,
        "kernel_release": release, "kernel_abi": "little-endian AArch64",
        "module_count": module_count,
        "boot_mode": "uboot" if cm311 else "mboot" if mso9385 else "flashboot",
        "ram_diagnostics": False,
        "external_firmware_included": c51 is not None,
        "device_boot_verified": False, "source_date_epoch": 0,
        "source_inputs_sha256": source_hashes,
        "toolchain": {name: run([name, "--version"], capture=True).splitlines()[0]
                      for name in toolchain_tools},
        "load_addresses": (
            {"Image": f"{CM311_LOAD:#010x}", "entry": f"{CM311_LOAD:#010x}",
             "dtb": "0x00020000", "BL31": f"{CM311_BL31:#010x}"} if cm311 else
            {"Image": f"{MSO9385_LOAD:#010x}", "entry": f"{MSO9385_LOAD:#010x}",
             "boot_partition_load": "0x24d00000", "uImage_offset": "0x200"} if mso9385 else
            {"bundle": "0x12000000", "Image": "0x02000000", "dtb": "0x10000000",
             "handoff": "0x11000000", "bl31_limit": f"{0x11000000 + TFA_BL31_WINDOW:#010x}"} if use_tfa else
            {"bundle": "0x12000000", "Image": "0x02000000", "dtb": "0x10000000",
             "handoff": "0x11000000", "smp_mailbox": "0x1100f000"}
        ),
    }
    if board in CV200_BOARDS:
        metadata["el3_runtime"] = "tf-a-bl31" if use_tfa else "legacy-cvpm"
    elif ec:
        metadata["el3_runtime"] = "tf-a-bl31" if use_tfa else "legacy-spin-table"
    elif cm311 and use_tfa:
        metadata["el3_runtime"] = "tf-a-bl31"
    if cm311:
        boot_fw = ("TF-A BL31 (plat/hisilicon/gk6323v100c)" if cm311_bl31_path is not None
                   else "existing per-unit BL31")
        metadata.update(details, image="Image", modules="modules.tar.gz", boot_firmware=boot_fw)
        if cm311_bl31_path is not None:
            metadata.update(bl31="bl31.bin", bl31_size=cm311_bl31_path.stat().st_size,
                            bl31_sha256=sha256(cm311_bl31_path))
        if cm311_bundle_uimage_path is not None:
            metadata.update(bundle_uimage=cm311_bundle_uimage_path.name,
                            bundle_uimage_size=cm311_bundle_uimage_path.stat().st_size,
                            bundle_uimage_sha256=sha256(cm311_bundle_uimage_path))
    elif mso9385:
        metadata.update(details, image="Image", modules="modules.tar.gz",
                        uimage_dtb="uImage-emmc-dtb", boot_firmware="factory MBoot")
    elif board == "1004":
        metadata.update({"format": "dvbip-kernel-build-v2", "image": "Image",
                         "modules": "modules.tar.gz", "variants": variant_metadata})
    else:
        metadata.update(details)
    if "-DHISTB_CV200_DEEP_PM=1" in all_flags:
        metadata["resident_monitor"] = {
            "runtime": "TF-A BL31 (plat/hisilicon/dvbip)" if use_tfa else "legacy hi3798cv200-pm",
            "abi": "CVPM-2",
            "cpu_lifecycle": "PSCI-1.1-SMC" if use_tfa else "PSCI-1.0-SMC",
            "advca_sip": "0xc200a001 (cmd 0..3)",
            "soc": "hi3798cv200", "embedded_vendor_c51": True,
            "c51_redistribution_rights": "not granted by monitor source license",
            "system_suspend": "CVPM SiP, gated by each DTB's system_suspend_enabled policy",
            "query_capabilities": 7,
            "system_off": "PSCI SYSTEM_OFF 0x84000008, CPU0, never returns",
            "poweroff_config": "CVPM op5: raw IR low/high, timeout U32_MAX, flags 1",
            "poweroff_wake": "one raw IR key; C51 wdgon=1; SYS+8 reset-on-wake",
            "poweroff_timeout": "U32_MAX BSP parameter; source decrements it, not an infinite sentinel",
            "poweroff_retention": False,
            "poweroff_failure": "bounded UART0 diagnostic, terminal halt, not power removal",
            "poweroff_hardware_verified": False,
            "c51_provenance": {
                "source": CV200_C51_SOURCE,
                "input": CV200_C51_DEFAULT if c51_bundled else "external",
                "bytes": len(c51), "sha256": hashlib.sha256(c51).hexdigest(),
            },
            "deep_standby_hardware_verified": False,
        }
    output_file(directory / "metadata.json", directory).write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
    (directory / "SHA256SUMS").write_text("".join(f"{sha256(directory / name)}  {name}\n" for name in sorted(names)))
    update = [sys.executable, workspace / "scripts/updates.py",
              "--kernel-output", workspace / "out/kernel", "--kernel-source", kernel,
              "--output", workspace / "out/updates", "--boards", board]
    if board == "1004":
        update.extend(("--1004-variant", variant_1004))
    run(update)
    print(f"Built {release}: {directory}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("kernel", "ffmpeg", "all"), default="kernel",
                        help="build component (default: kernel)")
    parser.add_argument("--boards",
                        help="kernel boards: one, comma-separated, or all: " + ",".join(BOARD_CHOICES))
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 32))
    parser.add_argument("--1004-variant", dest="variant_1004", choices=("all", *DTBS_1004),
                        help="1004 RF variants to build (default: all)")
    parser.add_argument("--c51-firmware", type=Path,
                        help=f"matching C51 raw binary or BSP word array (default: {CV200_C51_DEFAULT})")
    parser.add_argument("--el3", choices=("tfa", "legacy"), default="tfa",
                        help="EL3 runtime for CV200, MV310, and CM311-5S boards (default: tfa)")
    parser.add_argument("--mv310-tfa", action="store_true",
                        help="force TF-A BL31 (plat/hisilicon/hi3798mv310) for HG680-KA/KB (enabled by default with --el3 tfa)")
    parser.add_argument("--cm311-5s-tfa", action="store_true",
                        help="force TF-A BL31 and standalone A32 bundle for cm311-5s (enabled by default with --el3 tfa)")
    parser.add_argument("--tfa-dir", type=Path,
                        help="path to Trusted Firmware-A source with plat/hisilicon/<plat>")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if args.target in ("kernel", "all") and args.boards is None:
        parser.error("kernel builds require explicit --boards")
    if args.target == "ffmpeg" and (any(value is not None for value in
                                        (args.boards, args.variant_1004, args.c51_firmware, args.tfa_dir))
                                    or args.mv310_tfa or args.cm311_5s_tfa):
        parser.error("--boards, --1004-variant, --c51-firmware, --mv310-tfa, --cm311-5s-tfa and --tfa-dir apply to kernel builds")
    try:
        boards, resolved_1004 = resolve_board_selection(args.boards, args.variant_1004)
    except ValueError as err:
        parser.error(str(err))
    if args.target != "ffmpeg" and not boards:
        parser.error("--boards must be all or a unique comma-separated subset of " + ",".join(BOARD_CHOICES))
    needs_c51 = any(board in CV200_BOARDS for board in boards)
    tfa_plats: list[str] = []
    if args.el3 == "tfa" and any(board in CV200_BOARDS for board in boards):
        tfa_plats.append("dvbip")
    if (args.el3 == "tfa" or args.mv310_tfa) and any(board in MV310_BOARDS for board in boards):
        tfa_plats.append("hi3798mv310")
    if (args.el3 == "tfa" or args.cm311_5s_tfa) and "cm311-5s" in boards:
        tfa_plats.append("gk6323v100c")
    needs_tfa = bool(tfa_plats)
    try:
        require(sys.version_info >= (3, 11), "Install Python 3.11 or newer")
        require(platform.system() == "Linux", "Use a Linux build host")
        workspace = Path(__file__).resolve().parents[1]
        require(not any(character.isspace() for character in str(workspace)),
                "Linux Kbuild requires a workspace path without whitespace")
        c51_path = args.c51_firmware or workspace / CV200_C51_DEFAULT
        firmware = read_c51_firmware(c51_path.expanduser()) if needs_c51 else None
        tfa_dir = locate_tfa_dir(workspace, args.tfa_dir, tuple(tfa_plats)) if needs_tfa else None
        if needs_tfa:
            require(tfa_dir is not None,
                    "Missing TF-A source (expected workspace/tf-a); run repo sync, pass --tfa-dir, or use --el3 legacy")
        kernel = workspace / "kernel"
        require(kernel.is_dir() and not kernel.is_symlink() and (kernel / "Makefile").is_file(),
                "Incomplete checkout: workspace/kernel must be a real source directory; run repo sync")
        tools = ["make", "gcc", "g++"]
        if args.target in ("kernel", "all"):
            tools += ["clang", "ld.lld", "llvm-objcopy", "fdtget", "fdtput", "depmod", "modinfo", "dumpimage"]
            if needs_tfa:
                tools += ["aarch64-linux-gnu-gcc"]
        if args.target in ("ffmpeg", "all"):
            require((workspace / "ffmpeg/configure").is_file(),
                    "Incomplete checkout: missing ffmpeg/configure; run repo sync")
            tools += ["aarch64-linux-gnu-" + name for name in
                      ("gcc", "g++", "ar", "nm", "ranlib", "strip", "readelf")]
            tools += ["clang", "pkg-config", "dpkg-query"]
        for name in tools:
            require(shutil.which(name, path=ENV["PATH"]) is not None,
                    f"missing command {name}; run scripts/install-deps.sh")
        for board in boards:
            build_board(workspace, kernel, board, args.jobs, firmware, resolved_1004,
                        c51_bundled=args.c51_firmware is None, el3=args.el3, tfa_dir=tfa_dir,
                        mv310_tfa=args.mv310_tfa, cm311_5s_tfa=args.cm311_5s_tfa)
        if args.target in ("ffmpeg", "all"):
            subprocess.run([sys.executable, str(workspace / "scripts/ffmpeg.py"),
                            "--workspace", str(workspace), "--jobs", str(args.jobs)],
                           env=build_environment(), check=True)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"build: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
