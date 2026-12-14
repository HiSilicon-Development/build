#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Package checksum-bound public kernel build outputs; never contact a device."""
from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile

import kernel

HERE = Path(__file__).resolve().parent
FORMAT = "dvbip-kernel-update-v5"
DVBIP_CUSTOM_DEB_PROFILES = ("1001", "1002", "1004-mxl214", "1004-r858", "1006")
require = kernel.require
sha256 = kernel.sha256


def relative_name(name: str) -> PurePosixPath:
    require(isinstance(name, str) and bool(name), "empty/non-string payload path")
    path = PurePosixPath(name)
    require(not path.is_absolute() and all(part not in ("", ".", "..") for part in name.split("/"))
            and "\\" not in name and not any(ord(c) < 32 or ord(c) == 127 for c in name),
            f"unsafe payload path: {name!r}")
    return path


def input_file(root: Path, name: str) -> Path:
    path = root
    for component in relative_name(name).parts:
        path = path / component
        require(not path.is_symlink(), f"symlink input: {path}")
    require(path.is_file() and stat.S_ISREG(path.stat().st_mode), f"not a regular input: {path}")
    return path


def regular_files(root: Path) -> dict[str, Path]:
    require(root.is_dir() and not root.is_symlink(), f"not a regular directory: {root}")
    result = {}
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        require(stat.S_ISREG(mode) or stat.S_ISDIR(mode), f"unsafe payload object: {path}")
        name = path.relative_to(root).as_posix()
        relative_name(name)
        if stat.S_ISREG(mode):
            result[name] = path
    return result


def hashes(root: Path) -> dict[str, str]:
    return {name: sha256(path) for name, path in regular_files(root).items()}


def read_sums(root: Path) -> dict[str, str]:
    result = {}
    for line in input_file(root, "SHA256SUMS").read_text().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        require(match is not None, f"malformed SHA256SUMS line: {line!r}")
        digest, name = match.groups()
        require(name not in result and name != "SHA256SUMS", f"duplicate/self checksum: {name}")
        require(sha256(input_file(root, name)) == digest, f"build checksum mismatch: {name}")
        result[name] = digest
    require(bool(result), "empty SHA256SUMS")
    return result


def copy_file(source: Path, target: Path) -> None:
    require(source.is_file() and not source.is_symlink(), f"not a regular input: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    target.chmod(0o644)


def fdt(dtb: Path, node: str, prop: str) -> str:
    return kernel.run(["fdtget", "-t", "s", dtb, node, prop], capture=True).strip()


def active_node(dtb: Path, node: str) -> None:
    while True:
        properties = kernel.run(["fdtget", "-p", dtb, node], capture=True).splitlines()
        if "status" in properties:
            require(fdt(dtb, node, "status") in ("ok", "okay"), f"disabled RF node: {node}")
        if node == "/":
            return
        node = str(PurePosixPath(node).parent)


def verify_rf(dtb: Path, variant: str) -> None:
    first = "/soc@f0000000/i2c@8b12000/demodulator@50"
    active_node(dtb, first)
    if variant == "mxl214":
        require("maxlinear,mxl214" in fdt(dtb, first, "compatible").split(), "DTB does not select MxL214")
    else:
        for node in (first, "/soc@f0000000/i2c@8b11000/demodulator@50"):
            active_node(dtb, node)
            require("hisilicon,hi3130" in fdt(dtb, node, "compatible").split(), "DTB lacks selected Hi3130/R858")


def derive_layout(dtb: Path, board: str) -> dict:
    args = fdt(dtb, "/chosen", "bootargs").split()
    layouts = [arg.removeprefix("blkdevparts=") for arg in args if arg.startswith("blkdevparts=")]
    roots = [arg.removeprefix("root=") for arg in args if arg.startswith("root=")]
    require(len(layouts) == len(roots) == 1 and layouts[0].startswith("mmcblk0:"), "ambiguous DTB eMMC/root layout")
    root = re.fullmatch(r"/dev/mmcblk0p([1-9][0-9]*)", roots[0])
    require(root is not None, "DTB root is not an eMMC partition")
    parts = []
    for field in layouts[0][len("mmcblk0:"):].split(","):
        match = re.fullmatch(r"(-|[1-9][0-9]*[KMG]?)\(([A-Za-z0-9_-]+)\)", field)
        require(match is not None, f"unsupported/ambiguous DTB partition: {field}")
        size, label = match.groups()
        if size == "-":
            length = None
        else:
            quantity = re.fullmatch(r"([0-9]+)([KMG]?)", size)
            length = int(quantity[1]) * {"": 1, "K": 1024, "M": kernel.MIB, "G": 1024 ** 3}[quantity[2]]
            require(length % kernel.MIB == 0, "DTB partition is not MiB-aligned")
        parts.append((label, length))
    labels = [label for label, _ in parts]
    require(len(set(labels)) == len(labels) and labels[-1] == "rootfs" and parts[-1][1] is None
            and all(size is not None for _, size in parts[:-1]), "DTB layout must end in one remainder rootfs")
    root_number = int(root[1])
    require(root_number == len(parts), "DTB root partition does not select rootfs")
    label = "recovery" if board == "1004" else "trustedcore" if board in ("1001", "1006") else "kernel"
    require(label in labels and sum(name in ("kernel", "trustedcore", "recovery") for name in labels) == 1,
            "DTB has missing/ambiguous kernel partition")
    number = labels.index(label) + 1
    name = "kernel.p4.img" if board == "1002" else label + ".img"
    return {"kernel_container": name, "kernel_partition": f"/dev/mmcblk0p{number}",
            "kernel_bytes": parts[number - 1][1], "kernel_partition_number": number,
            "rootfs_partition_number": root_number,
            "partition_prefix_mib": [size // kernel.MIB for _, size in parts[:-1]]}


def verify_container(container: Path, board: str, dtb: Path, image: Path,
                     bundle: Path, uimage: Path, release: str, layout: dict) -> None:
    """Public adaptation of the private CRC/Android/embedded-payload checks."""
    raw = container.read_bytes()
    require(len(raw) == layout["kernel_bytes"], "container length differs from DTB partition")
    offset = kernel.UIMAGE_OFFSET if board == "1002" else 0x4000 if board in ("1001", "1006") else 0
    data = uimage.read_bytes()
    payload = bundle.read_bytes()
    kernel.validate_uimage(data, payload, release, load_address=0x12000000, architecture=2)
    require(raw[offset:offset + len(data)] == data, "container does not contain the matching uImage")
    require(not any(raw[offset + len(data):]), "container has nonzero trailing padding")
    require(payload.count(dtb.read_bytes()) == 1 and payload.endswith(image.read_bytes()),
            "bundle does not embed the exact selected DTB and Image")
    if board in ("1001", "1002", "1006"):
        android = kernel.ANDROID_OFFSET if board == "1002" else 0
        require(raw[android:android + 8] == b"ANDROID!", "missing Android container header")
        require(struct.unpack_from("<I", raw, android + 8)[0] == len(data), "Android kernel length mismatch")
        identity = hashlib.sha1(data + struct.pack("<III", len(data), 0, 0) + (b"\0" * 4 if board == "1002" else b"")).digest()
        require(raw[android + 576:android + 596] == identity, "Android container identity mismatch")
        expected = kernel.android_template(len(raw), android)
        struct.pack_into("<I", expected, android + 8, len(data))
        expected[android + 576:android + 596] = identity
        expected[offset:offset + len(data)] = data
        require(raw == expected, "unexpected Android container header/prefix bytes")


def extract_modules(archive_path: Path, stage: Path, release: str) -> None:
    seen = set()
    prefix = "lib/modules/" + release
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            name = member.name
            relative_name(name)
            require(name not in seen, f"duplicate module archive member: {name}")
            seen.add(name)
            require(member.isdir() or member.isfile(), f"link/special module archive member: {name}")
            require(name in ("lib", "lib/modules", prefix) or name.startswith(prefix + "/"),
                    f"foreign module archive payload: {name}")
            require(not any(part in ("build", "source") for part in PurePosixPath(name).parts[3:]),
                    f"host module path: {name}")
            target = stage / name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                target.chmod(0o755)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o644)


def validate_modules(stage: Path, source: Path, metadata: dict) -> Path:
    release = metadata["kernel_release"]
    modules = stage / "lib/modules" / release
    files = regular_files(modules)
    require("modules.dep" in files, "module archive lacks dependency index")
    ko = [path for name, path in files.items() if name.endswith(".ko")]
    require(bool(ko) and len(ko) == metadata.get("module_count"), "module count mismatch")
    require(not any(".ko" in path.name and path.suffix != ".ko" for path in files.values()),
            "compressed/unknown module representation is unsupported")
    for path in ko:
        with path.open("rb") as stream:
            header = stream.read(20)
        require(len(header) == 20 and header[:6] == b"\x7fELF\x02\x01" and struct.unpack("<HH", header[16:20]) == (1, 183),
                f"not a little-endian AArch64 ET_REL module: {path}")
        magic = kernel.run(["modinfo", "-F", "vermagic", path], capture=True).split()
        require(magic and magic[0] == release and {"aarch64", "SMP", "modversions", "mod_unload"} <= set(magic),
                f"module ABI mismatch: {path}")
    require(input_file(source, "Module.symvers").stat().st_size > 0, "empty module symbol versions")
    # depmod may regenerate indexes: use a disposable copy, never alter the delivered build tree.
    with tempfile.TemporaryDirectory(prefix="depmod-", dir=stage.parent) as work:
        check = Path(work)
        shutil.copytree(stage / "lib", check / "lib")
        result = subprocess.run(["depmod", "-b", str(check), "-e", "-E", str(source / "Module.symvers"), release],
                                text=True, capture_output=True, env={**kernel.ENV, "LC_ALL": "C"})
        require(result.returncode == 0 and not result.stderr.strip(),
                f"module dependency/symbol-version check failed: {result.stderr}")
    return modules


def verify_source_inputs(metadata: dict, board: str, dtbs: list[Path]) -> None:
    inputs = metadata.get("source_inputs_sha256")
    require(isinstance(inputs, dict) and inputs, "missing source input hashes")
    required = {"kernel/Makefile", "scripts/kernel.py"}
    if board == "cm311-3":
        required.add("kernel/arch/arm64/configs/cm311_3_mso9385_defconfig")
        required.update("kernel/arch/arm64/boot/dts/mstar/" + dtb.with_suffix(".dts").name for dtb in dtbs)
    elif board == "cm311-5s":
        required.add("kernel/arch/arm64/configs/cm311_5s_defconfig")
        required.update("kernel/arch/arm64/boot/dts/goke/" + dtb.with_suffix(".dts").name for dtb in dtbs)
        if metadata.get("el3_runtime") == "tf-a-bl31":
            required.add("scripts/boot/gk6323v100c-arm32-to-arm64-bundle.S")
            required.update("tf-a/" + rel for rel in kernel.tfa_plat_sources(board))
    else:
        required.add("scripts/boot/hi3798cv200-arm32-to-arm64-bundle.S")
        if metadata.get("el3_runtime") == "tf-a-bl31":
            required.update("tf-a/" + rel for rel in kernel.tfa_plat_sources(board))
        else:
            required.add("scripts/boot/hi3798cv200-arm64-linux-entry.S")
        if board in kernel.MV310_BOARDS:
            required.add("kernel/arch/arm64/configs/hi3798mv310_defconfig")
            required.add(f"kernel/arch/arm64/configs/{board}_defconfig")
        else:
            required.add("kernel/arch/arm64/configs/hi3798cv200_defconfig")
            required.add(f"kernel/arch/arm64/configs/dvbip_{board}_defconfig")
        required.update("kernel/arch/arm64/boot/dts/hisilicon/" + dtb.with_suffix(".dts").name for dtb in dtbs)
    require(required <= inputs.keys(), "source input hashes lack required board/build inputs")
    for name, digest in inputs.items():
        relative_name(name)
        require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
                "invalid source input digest")
    # These hashes attest the historical build inputs. A later source checkout
    # need not be identical; actual delivered inputs are verified by SHA256SUMS.


def prepare_build(kernel_output: Path, kernel_source: Path, board: str, variants: list[str], work: Path) -> dict:
    source = kernel_output / board
    require(source.is_dir() and not source.is_symlink(), f"missing/unsafe board output: {source}")
    sums = read_sums(source)
    require({"metadata.json", "Image", "kernel.config", "Module.symvers", "modules.tar.gz"} <= sums.keys(),
            "build checksums lack mandatory inputs")
    metadata = json.loads(input_file(source, "metadata.json").read_text())
    version, release = metadata.get("kernel_version", ""), metadata.get("kernel_release", "")
    require(isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+_-]*", version), "unsupported kernel version")
    if board == "cm311-3":
        prefix, expected_soc, expected_mode = "-cm311-3", "mso9385", "mboot"
    elif board == "cm311-5s":
        prefix, expected_soc, expected_mode = "-cm311-5s", "gk6323v100c", "uboot"
    elif board in kernel.MV310_BOARDS:
        prefix, expected_soc, expected_mode = f"-{board}-mv310", "hi3798mv310", "flashboot"
    else:
        prefix, expected_soc, expected_mode = "-dvbip-" + board, "hi3798cv200", "flashboot"
    require(isinstance(release, str) and len(release) < 64 and release.startswith(version)
            and re.fullmatch(re.escape(prefix) + r"(?:-[A-Za-z0-9][A-Za-z0-9._+-]*)?", release[len(version):]),
            "kernel release does not identify the selected board")
    require(metadata.get("board") == board and metadata.get("soc") == expected_soc
            and metadata.get("kernel_abi") == "little-endian AArch64" and metadata.get("boot_mode") == expected_mode
            and metadata.get("ram_diagnostics") is False, f"not the selected production ARM64 {expected_mode} build")
    cfg = kernel.read_config(source / "kernel.config")
    require(cfg.get("CONFIG_64BIT") == "y", "kernel config is not 64-bit")
    if board in ("cm311-3", "cm311-5s"):
        require(cfg.get("CONFIG_LOCALVERSION") == f'"{release[len(version):]}"', "kernel config LOCALVERSION mismatch")
    else:
        kernel.validate_config(source / "kernel.config", release[len(version):], board in kernel.MV310_BOARDS)
    max_img = kernel.CM311_BL31 - kernel.CM311_LOAD if board == "cm311-5s" else 0x10000000 - 0x02000000
    kernel.validate_image(source / "Image", max_runtime_size=max_img)
    entries = {}
    dtbs = []
    if board == "cm311-3":
        dtb = input_file(source, "mstar-mso9385-cm311-3.dtb")
        boot_img = input_file(source, "boot.img")
        require("mstar-mso9385-cm311-3.dtb" in sums and "boot.img" in sums, "missing CM311-3 dtb/boot.img checksums")
        kernel.validate_dtb(dtb, "cm311-3")
        raw_boot = boot_img.read_bytes()
        require(len(raw_boot) <= kernel.MSO9385_BOOT_MAX and raw_boot[:512] == bytes(512),
                "invalid CM311-3 boot.img 512B zero prefix or size")
        dtb_bytes = dtb.read_bytes()
        require(raw_boot.endswith(dtb_bytes), "CM311-3 boot.img appended DTB mismatch")
        uimage = raw_boot[512:-len(dtb_bytes)]
        kernel.validate_uimage(uimage, (source / "Image").read_bytes(), release,
                               load_address=kernel.MSO9385_LOAD, architecture=2, compression=0)
        layout = {
            "kernel_container": "boot.img",
            "kernel_bytes": len(raw_boot),
            "kernel_partition": "/dev/disk/by-partlabel/boot",
            "dtb_partition": "/dev/disk/by-partlabel/dtb",
            "dtb_bytes": len(dtb_bytes),
        }
        entries["none"] = {"container": boot_img, "dtb": dtb, "layout": layout}
        dtbs.append(dtb)
    elif board == "cm311-5s":
        dtb = input_file(source, "gk6323v100c-cm311-5s.dtb")
        uimage_path = input_file(source, "kernel.uImage")
        require("gk6323v100c-cm311-5s.dtb" in sums and "kernel.uImage" in sums,
                "missing CM311-5S dtb/uImage checksums")
        kernel.validate_dtb(dtb, "cm311-5s")
        uimage = uimage_path.read_bytes()
        kernel.validate_uimage(uimage, (source / "Image").read_bytes(), release,
                               load_address=kernel.CM311_LOAD, architecture=22, compression=1)
        require(len(uimage) <= kernel.CM311_UIMAGE_MAX, "CM311-5S uImage exceeds 8 MiB window")
        dtb_bytes = dtb.read_bytes()
        padded_uimage = uimage + bytes(-len(uimage) % 512)
        body = dtb_bytes.ljust(kernel.CM311_DTB_SLOT, b"\0") + padded_uimage
        body_path = work / "cm311-5s-kernel-body.bin"
        body_path.write_bytes(body)
        layout = {
            "kernel_container": "kernel-body.bin",
            "kernel_bytes": len(body),
            "kernel_partition": "/dev/mmcblk0p4",
            "kernel_partition_offset": 2 * kernel.MIB,
            "dtb_bytes": len(dtb_bytes),
        }
        entries["none"] = {"container": body_path, "dtb": dtb, "layout": layout}
        dtbs.append(dtb)
    else:
        for variant in variants:
            details = metadata.get("variants", {}).get(variant) if board == "1004" else metadata
            require(isinstance(details, dict), f"missing requested RF variant: {variant}")
            require(details.get("container") in sums and details.get("dtb") in sums, "unbound DTB/container input")
            container, dtb = input_file(source, details["container"]), input_file(source, details["dtb"])
            expected_dtb = kernel.DTBS_1004[variant] if board == "1004" else f"hi3798mv310-{board}.dtb" if board in kernel.MV310_BOARDS else f"hi3798cv200-dvbip-{board}.dtb"
            expected_parent = PurePosixPath("variants", variant) if board == "1004" else PurePosixPath(".")
            require(details["dtb"] == (expected_parent / expected_dtb).as_posix(), "DTB path/profile mismatch")
            kernel.validate_dtb(dtb, board, variant if board == "1004" else None)
            if board == "1004":
                verify_rf(dtb, variant)
                require(details.get("container_sha256") == sha256(container) and details.get("dtb_sha256") == sha256(dtb), "RF metadata digest mismatch")
            layout = derive_layout(dtb, board)
            require(details["container"] == (expected_parent / layout["kernel_container"]).as_posix()
                    and details.get("container_size") == layout["kernel_bytes"], "container metadata/layout mismatch")
            evidence = []
            for name in ("bundle.bin", "kernel.uImage"):
                relative = (expected_parent / name).as_posix()
                require(relative in sums, f"build checksums lack {relative}")
                evidence.append(input_file(source, relative))
            verify_container(container, board, dtb, source / "Image", *evidence, release, layout)
            entries[variant] = {"container": container, "dtb": dtb, "layout": layout}
            dtbs.append(dtb)
    verify_source_inputs(metadata, board, dtbs)
    stage = work / (board + "-modules")
    stage.mkdir()
    extract_modules(source / "modules.tar.gz", stage, release)
    modules = validate_modules(stage, source, metadata)
    return {"source": source, "metadata": metadata, "variants": entries, "modules": modules,
            "module_hashes": hashes(modules)}


def render_installer(manifest: dict, template: str) -> str:
    board = manifest["board"]
    if board == "cm311-3":
        substitutions = {
            "BOARD": board, "RELEASE": manifest["kernel_release"],
            "IMAGE": manifest["kernel_container"], "BYTES": str(manifest["kernel_bytes"]),
            "SHA256": manifest["kernel_sha256"],
            "DTB_FILE": manifest["dtb"], "DTB_BYTES": str(manifest["dtb_bytes"]),
            "DTB_SHA256": manifest["dtb_sha256"],
        }
    elif board == "cm311-5s":
        substitutions = {
            "BOARD": board, "RELEASE": manifest["kernel_release"],
            "IMAGE": manifest["kernel_container"], "BYTES": str(manifest["kernel_bytes"]),
            "SHA256": manifest["kernel_sha256"],
        }
    else:
        substitutions = {"BOARD": board, "RELEASE": manifest["kernel_release"],
                         "IMAGE": manifest["kernel_container"], "BYTES": str(manifest["kernel_bytes"]),
                         "SHA256": manifest["kernel_sha256"], "PARTITION": manifest["kernel_partition"],
                         "VARIANT": manifest["rf_variant"], "PREFIX_MIB": json.dumps(manifest["partition_prefix_mib"]),
                         "KERNEL_NUMBER": str(manifest["kernel_partition_number"]), "ROOT_NUMBER": str(manifest["rootfs_partition_number"])}
    for key, value in substitutions.items():
        token = "@" + key + "@"
        require(template.count(token) == 1, f"missing/repeated installer token: {token}")
        template = template.replace(token, value)
    require(re.search(r"@[A-Z_0-9]+@", template) is None, "unrendered installer token")
    return template


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def archive_package(root: Path, destination: Path) -> None:
    expected = {root.name + "/" + name: digest for name, digest in hashes(root).items()}
    with destination.open("xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for path in [root, *sorted(root.rglob("*"))]:
                    info = archive.gettarinfo(str(path), arcname=path.relative_to(root.parent).as_posix())
                    require(info.isdir() or info.isfile(), f"unsafe archive object: {path}")
                    info.uid = info.gid = info.mtime = 0
                    info.uname = info.gname = "root"
                    info.mode = 0o755 if info.isdir() or path == root / "update.sh" else 0o644
                    if info.isfile():
                        with path.open("rb") as stream:
                            archive.addfile(info, stream)
                    else:
                        archive.addfile(info)
    seen, observed = set(), {}
    with tarfile.open(destination, "r:gz") as archive:
        for member in archive:
            path = relative_name(member.name)
            require(path.parts[0] == root.name and member.name not in seen and (member.isfile() or member.isdir()),
                    f"unsafe/duplicate archive member: {member.name}")
            seen.add(member.name)
            if member.isfile():
                with archive.extractfile(member) as stream:
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                observed[member.name] = digest.hexdigest()
    require(observed == expected, "archived payload differs from validated package")


def assemble(prepared: dict, variant: str, work: Path, kernel_source: Path, date: str, template: str) -> Path:
    metadata = prepared["metadata"]
    board, release = metadata["board"], metadata["kernel_release"]
    profile = board + ("-" + variant if board == "1004" else "")
    root = work / ("update-" + profile)
    root.mkdir()
    entry = prepared["variants"][variant]
    manifest = {"format": FORMAT, "board": board, "profile": profile, "rf_variant": variant,
                "kernel_release": release, "kernel_version": metadata["kernel_version"], "release_date": date,
                **entry["layout"], "kernel_sha256": sha256(entry["container"]),
                "module_count": metadata["module_count"], "module_hashes": prepared["module_hashes"],
                "dtb": entry["dtb"].name,
                "dtb_sha256": sha256(entry["dtb"]), "image_sha256": sha256(prepared["source"] / "Image"),
                "hardware_verified_for_this_package": False, "activation": "next-reboot"}
    if metadata.get("external_firmware_included"):
        manifest["distribution"] = "vendor-c51-permission-required"
    copy_file(entry["container"], root / manifest["kernel_container"])
    if board == "cm311-3":
        copy_file(entry["dtb"], root / manifest["dtb"])
    for name, path in regular_files(prepared["modules"]).items():
        copy_file(path, root / "modules" / release / name)
    require(hashes(root / "modules" / release) == manifest["module_hashes"], "copied module integrity mismatch")
    for original, target in (("metadata.json", "build-metadata.json"), ("SHA256SUMS", "build-SHA256SUMS"),
                             ("kernel.config", "kernel.config"), ("Module.symvers", "Module.symvers")):
        copy_file(input_file(prepared["source"], original), root / target)
    for original, target in (("COPYING", "COPYING"), ("LICENSES/preferred/GPL-2.0", "GPL-2.0"),
                             ("LICENSES/exceptions/Linux-syscall-note", "Linux-syscall-note")):
        copy_file(input_file(kernel_source, original), root / "notices" / target)
    (root / "notices/SOURCE.txt").write_text(
        "Kernel/modules and public boot sources retain their individual source licenses; see COPYING, GPL-2.0 and Linux-syscall-note.\n"
        "Retain the matching kernel source, boot sources and build scripts identified by build-metadata.json source_inputs_sha256.\n"
        "kernel.config and Module.symvers preserve build evidence. This package is not a source distribution.\n"
        "No separate runtime firmware is installed. Existing target firmware is unchanged.\n"
        "CVPM monitor sources are GPL-2.0-only; any vendor C51 embedded in the boot container is a separate licensing boundary.\n"
        "Monitor source licensing does not grant vendor C51 redistribution rights. Do not redistribute embedded vendor bytes without permission.\n"
        "No hardware boot, RF, GPU or standby acceptance is implied by host integrity checks.\n")
    if "resident_monitor" in metadata:
        manifest["resident_monitor"] = metadata["resident_monitor"]
        write_json(root / "resident-monitor.json", metadata["resident_monitor"])
    write_json(root / "manifest.json", manifest)
    (root / "update.sh").write_text(render_installer(manifest, template))
    (root / "update.sh").chmod(0o755)
    (root / "README.txt").write_text(
        f"HiSTB {profile} kernel update: {release}\n"
        "Extract this archive and run ./update.sh --check on the target before installing.\n"
        "Run ./update.sh to install the matching kernel and modules; reboot is not automatic.\n"
        "--reboot explicitly requests reboot. --force bypasses only the board identity tag, never RF/layout/ABI/integrity checks.\n"
        "Keep a backup and recovery access. No rootfs, bootloader, identity data or separate runtime firmware is installed.\n"
        + ("This container embeds separately licensed vendor C51 firmware. Do not redistribute without permission.\n"
           if metadata.get("external_firmware_included") else "") +
        "Host integrity checks are not physical boot, RF or standby acceptance.\n"
        "Other module releases and unpackaged files are preserved. /lib/firmware and system configuration remain unchanged.\n")
    require(sha256(root / manifest["kernel_container"]) == manifest["kernel_sha256"], "copied kernel integrity mismatch")
    (root / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in hashes(root).items()))
    require(read_sums(root) == {name: digest for name, digest in hashes(root).items() if name != "SHA256SUMS"}, "package checksum coverage mismatch")
    archive = work / f"update-{profile}-{metadata['kernel_version']}-{date}.tar.gz"
    archive_package(root, archive)
    archive.with_name(archive.name + ".sha256").write_text(f"{sha256(archive)}  {archive.name}\n")
    return archive


def dir_size_kb(path: Path) -> int:
    total = sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())
    return max(1, (total + 1023) // 1024)


def assemble_custom_deb(prepared: dict, variant: str, work: Path, date: str,
                        maintainer: str = "Custom Kernel Builder <custom@localhost>") -> Path:
    """Build an unsigned, self-contained custom kernel+modules .deb for any supported board."""
    metadata = prepared["metadata"]
    board, release = metadata["board"], metadata["kernel_release"]
    kver = metadata["kernel_version"]
    profile = board + ("-" + variant if board == "1004" else "")
    entry = prepared["variants"][variant]
    layout = entry["layout"]
    kpart = layout["kernel_partition"]
    kimg = layout["kernel_container"]
    kbytes = int(layout["kernel_bytes"])
    koffset = int(layout.get("kernel_partition_offset", 0))
    ksha = sha256(entry["container"])
    is_dvbip = profile in DVBIP_CUSTOM_DEB_PROFILES

    if is_dvbip:
        pkg_name = f"dvbip-kernel-{profile}-custom"
        stage_rel = f"usr/lib/dvbip-kernel/{profile}"
        backup_dir = "/var/backups/dvbip-kernel/prev"
    elif board in kernel.MV310_BOARDS:
        pkg_name = f"histb-kernel-{profile}-custom"
        stage_rel = f"usr/lib/histb-kernel/{profile}"
        backup_dir = f"/var/backups/histb-kernel-{profile}/prev"
    else:
        pkg_name = f"linux-kernel-{profile}-custom"
        stage_rel = f"usr/lib/linux-kernel/{profile}"
        backup_dir = f"/var/backups/linux-kernel-{profile}/prev"

    pkg_ver = f"{kver}-{date}"
    stage = work / f"deb-{profile}"
    stage.mkdir()

    copy_file(entry["container"], stage / stage_rel / kimg)
    dtb_file = entry["dtb"].name
    dtb_part = layout.get("dtb_partition", "")
    dtb_bytes = int(layout.get("dtb_bytes", 0))
    dtb_sha = sha256(entry["dtb"])
    if board == "cm311-3":
        copy_file(entry["dtb"], stage / stage_rel / dtb_file)

    mod_tar = stage / stage_rel / "modules.tar.gz"
    mod_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(mod_tar, "w:gz") as mtf:
        for rel, src in regular_files(prepared["modules"]).items():
            mtf.add(src, arcname=f"{release}/{rel}")
    mod_tar.chmod(0o644)

    if is_dvbip:
        board_check = f"""    DETECTED=""
    if [ -f /etc/dvbip-board ]; then
        DETECTED=$(tr -d '[:space:]' < /etc/dvbip-board)
    elif [ -f /proc/device-tree/model ]; then
        MODEL=$(tr -d '\\0' < /proc/device-tree/model)
        case "$MODEL" in
            *1001*) DETECTED="1001" ;;
            *1002*) DETECTED="1002" ;;
            *1004*) DETECTED="1004" ;;
            *1006*) DETECTED="1006" ;;
        esac
    fi
    if [ -n "$DETECTED" ] && [ "$DETECTED" != "{board}" ]; then
        echo "错误：当前板型为 DVBIP-$DETECTED，禁止安装 DVBIP-{profile} 内核包！" >&2
        echo "如确认无误需强制覆盖，请设置 FORCE_BOARD=1 后重试。" >&2
        exit 1
    fi"""
    else:
        compat_token = board.lower()
        board_check = f"""    if [ -f /proc/device-tree/compatible ]; then
        COMPAT=$(tr '\\0' ' ' < /proc/device-tree/compatible | tr '[:upper:]' '[:lower:]')
        case "$COMPAT" in
            *{compat_token}*) ;;
            *)
                echo "错误：当前设备 compatible ($COMPAT) 与目标板型 {profile} 不匹配！" >&2
                echo "如确认无误需强制覆盖，请设置 FORCE_BOARD=1 后重试。" >&2
                exit 1
                ;;
        esac
    fi"""

    dtb_preinst = ""
    if board == "cm311-3":
        dtb_preinst = f"""
if [ ! -b "{dtb_part}" ]; then
    echo "错误：未找到 DTB 分区 {dtb_part}" >&2
    exit 1
fi
DTB_PART_SIZE=$(blockdev --getsize64 "{dtb_part}")
if [ "$DTB_PART_SIZE" -lt "{dtb_bytes}" ]; then
    echo "错误：分区 {dtb_part} 容量 ($DTB_PART_SIZE) 小于 DTB 大小 ({dtb_bytes})" >&2
    exit 1
fi
"""

    preinst = f"""#!/bin/bash
set -euo pipefail

if command -v ischroot >/dev/null 2>&1 && ischroot; then
    exit 0
fi

KPART="{kpart}"
KBYTES="{kbytes}"
KOFFSET="{koffset}"

if [ "${{FORCE_BOARD:-${{DVBIP_FORCE_BOARD:-0}}}}" != "1" ]; then
{board_check}
fi

if [ ! -b "$KPART" ]; then
    echo "错误：未找到内核分区 $KPART" >&2
    exit 1
fi

PART_SIZE=$(blockdev --getsize64 "$KPART")
NEED_SIZE=$((KOFFSET + KBYTES))
if [ "$PART_SIZE" -lt "$NEED_SIZE" ]; then
    echo "错误：分区 $KPART 容量 ($PART_SIZE) 小于所需写入区间 ($NEED_SIZE)" >&2
    exit 1
fi
{dtb_preinst}"""

    if board == "cm311-3":
        flash_body = f"""DTB_PART="{dtb_part}"
DTB_IMG="/{stage_rel}/{dtb_file}"
DTB_BYTES="{dtb_bytes}"
DTB_SHA="{dtb_sha}"
PREV_DTB="$BACKUP_DIR/dtb.img"

echo "正在备份当前 dtb/boot 分区到 $BACKUP_DIR ..."
dd if="$DTB_PART" of="$PREV_DTB" bs=4096 count=$(( (DTB_BYTES + 4095) / 4096 )) status=none
truncate -s "$DTB_BYTES" "$PREV_DTB"
dd if="$KPART" of="$PREV_IMG" bs=4096 count=$(( (KBYTES + 4095) / 4096 )) status=none
truncate -s "$KBYTES" "$PREV_IMG"
PREV_SHA=$(sha256sum "$PREV_IMG" | awk '{{print $1}}')
cat > "$BACKUP_DIR/meta.env" <<EOF
PREV_RELEASE="$PREV_REL"
PARTITION="$KPART"
BYTES="$KBYTES"
SHA256="$PREV_SHA"
DTB_PARTITION="$DTB_PART"
DTB_BYTES="$DTB_BYTES"
TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
EOF

echo "正在将自定义 DTB 与内核 $KREL 刷入 $DTB_PART / $KPART ..."
dd if="$DTB_IMG" of="$DTB_PART" bs=4096 conv=fsync status=none
dd if="$KIMG" of="$KPART" bs=4096 conv=fsync status=none
sync

DTB_RB=$(head -c "$DTB_BYTES" "$DTB_PART" | sha256sum | awk '{{print $1}}')
BOOT_RB=$(head -c "$KBYTES" "$KPART" | sha256sum | awk '{{print $1}}')
if [ "$DTB_RB" != "$DTB_SHA" ] || [ "$BOOT_RB" != "$KSHA" ]; then
    echo "错误：回读校验失败，正在自动恢复上一个备份..." >&2
    dd if="$PREV_DTB" of="$DTB_PART" bs=4096 conv=fsync status=none
    dd if="$PREV_IMG" of="$KPART" bs=4096 conv=fsync status=none
    sync
    exit 1
fi"""
    elif koffset > 0:
        flash_body = f"""KOFFSET="{koffset}"
echo "正在备份当前内核分区 $KPART (offset=$KOFFSET, $KBYTES 字节) 到 $PREV_IMG ..."
dd if="$KPART" of="$PREV_IMG" bs=4096 skip=$((KOFFSET / 4096)) count=$(( (KBYTES + 4095) / 4096 )) status=none
truncate -s "$KBYTES" "$PREV_IMG"
PREV_SHA=$(sha256sum "$PREV_IMG" | awk '{{print $1}}')
cat > "$BACKUP_DIR/meta.env" <<EOF
PREV_RELEASE="$PREV_REL"
PARTITION="$KPART"
OFFSET="$KOFFSET"
BYTES="$KBYTES"
SHA256="$PREV_SHA"
TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
EOF

echo "正在将自定义内核 $KREL 刷入 $KPART (offset=$KOFFSET) ..."
dd if="$KIMG" of="$KPART" bs=4096 seek=$((KOFFSET / 4096)) conv=notrunc,fsync status=none
sync

READBACK_SHA=$(dd if="$KPART" bs=4096 skip=$((KOFFSET / 4096)) count=$(( (KBYTES + 4095) / 4096 )) status=none | head -c "$KBYTES" | sha256sum | awk '{{print $1}}')
if [ "$READBACK_SHA" != "$KSHA" ]; then
    echo "错误：回读校验失败，正在自动恢复上一个内核备份..." >&2
    dd if="$PREV_IMG" of="$KPART" bs=4096 seek=$((KOFFSET / 4096)) conv=notrunc,fsync status=none
    sync
    exit 1
fi"""
    else:
        flash_body = f"""echo "正在备份当前内核分区 $KPART ($KBYTES 字节) 到 $PREV_IMG ..."
dd if="$KPART" of="$PREV_IMG" bs=4M count=$(( (KBYTES + 4194303) / 4194304 )) status=none
truncate -s "$KBYTES" "$PREV_IMG"
PREV_SHA=$(sha256sum "$PREV_IMG" | awk '{{print $1}}')
cat > "$BACKUP_DIR/meta.env" <<EOF
PREV_RELEASE="$PREV_REL"
PARTITION="$KPART"
BYTES="$KBYTES"
SHA256="$PREV_SHA"
TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
EOF

echo "正在将自定义内核 $KREL 刷入 $KPART ..."
dd if="$KIMG" of="$KPART" bs=4M conv=fsync status=none
sync

READBACK_SHA=$(head -c "$KBYTES" "$KPART" | sha256sum | awk '{{print $1}}')
if [ "$READBACK_SHA" != "$KSHA" ]; then
    echo "错误：回读校验失败，正在自动恢复上一个内核备份..." >&2
    dd if="$PREV_IMG" of="$KPART" bs=4M conv=fsync status=none
    sync
    exit 1
fi"""

    postinst = f"""#!/bin/bash
set -euo pipefail

KREL="{release}"
KPART="{kpart}"
KIMG="/{stage_rel}/{kimg}"
KBYTES="{kbytes}"
KSHA="{ksha}"
MOD_TAR="/{stage_rel}/modules.tar.gz"

mkdir -p /lib/modules
tar -xzf "$MOD_TAR" -C /lib/modules --no-same-owner
depmod -a "$KREL" || true

if command -v ischroot >/dev/null 2>&1 && ischroot; then
    exit 0
fi

BACKUP_DIR="{backup_dir}"
mkdir -p "$BACKUP_DIR"
PREV_IMG="$BACKUP_DIR/kernel.img"
PREV_REL=$(uname -r || echo "unknown")

{flash_body}

echo "自定义内核 $KREL 已安全刷入并通过 SHA-256 回读校验（重启后生效）。"
echo "旧内核已备份至 $BACKUP_DIR。"
"""

    postrm = """#!/bin/bash
set -euo pipefail
# Intentionally never erase or modify eMMC kernel/DTB partitions on removal.
exit 0
"""

    debian_dir = stage / "DEBIAN"
    debian_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (("preinst", preinst), ("postinst", postinst), ("postrm", postrm)):
        p = debian_dir / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    extra_headers = ""
    if is_dvbip:
        conflicts = [f"dvbip-kernel-{p}" for p in DVBIP_CUSTOM_DEB_PROFILES] + [
            f"dvbip-kernel-{p}-custom" for p in DVBIP_CUSTOM_DEB_PROFILES if p != profile
        ]
        conflicts_str = ", ".join(conflicts)
        extra_headers = (
            f"Provides: dvbip-kernel-{profile}\n"
            f"Conflicts: {conflicts_str}\n"
            f"Replaces: {conflicts_str}\n"
        )

    sz = dir_size_kb(stage)
    (debian_dir / "control").write_text(
        f"""Package: {pkg_name}
Version: {pkg_ver}
Architecture: arm64
Maintainer: {maintainer}
Installed-Size: {sz}
Protected: yes
Depends: kmod
{extra_headers}Section: kernel
Priority: optional
Description: Custom-built Linux {kver} kernel and modules for {profile}
 Unsigned locally built kernel and module package. Safely extracts
 /lib/modules/{release} without removing the running kernel's modules,
 flashes {kimg} to {kpart} with board verification, pre-flash backup,
 and SHA-256 readback check. Does not modify /lib/firmware.
""",
        encoding="utf-8",
    )
    deb_path = work / f"{pkg_name}_{pkg_ver}_arm64.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "-Zxz", "-b", str(stage), str(deb_path)],
                   check=True, stdout=subprocess.PIPE)
    deb_path.with_name(deb_path.name + ".sha256").write_text(f"{sha256(deb_path)}  {deb_path.name}\n")
    return deb_path


def output_path(path: Path) -> None:
    require(not path.is_symlink(), f"symlink output path: {path}")
    require(not path.exists() or stat.S_ISREG(path.stat().st_mode), f"special output path: {path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-output", type=Path, required=True)
    parser.add_argument("--kernel-source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--boards", required=True, help="comma-separated board IDs: " + ",".join(kernel.BOARD_CHOICES))
    parser.add_argument("--1004-variant", choices=("all", "mxl214", "r858"), default=None, dest="variant")
    parser.add_argument("--format", choices=("tar", "deb", "all"), default="tar",
                        help="output format: tar (.tar.gz updater), deb (unsigned custom .deb for any board), or all")
    parser.add_argument("--maintainer", default="Custom Kernel Builder <custom@localhost>",
                        help="Maintainer field for custom .deb packages")
    args = parser.parse_args()
    boards, resolved_1004 = kernel.resolve_board_selection(args.boards, args.variant)
    require(bool(boards), "invalid/duplicate board selection")
    kernel_output, kernel_source = args.kernel_output.resolve(), args.kernel_source.resolve()
    output = args.output.absolute()
    # Reject symlink components instead of silently publishing somewhere else.
    for component in [output, *output.parents]:
        require(not component.is_symlink(), f"symlink output directory component: {component}")
    require(not output.exists() or output.is_dir(), "output is not a directory")
    require(not output.resolve().is_relative_to(kernel_output) and not kernel_output.is_relative_to(output.resolve()), "build/archive output overlap")
    templates = {
        "default": input_file(HERE, "update.sh.in").read_text(),
        "cm311-3": input_file(HERE, "update-cm311-3.sh.in").read_text(),
        "cm311-5s": input_file(HERE, "update-cm311-5s.sh.in").read_text(),
    }
    date = datetime.date.today().strftime("%Y%m%d")
    # Stage on the destination filesystem. No final file is changed until every requested input/package passes.
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".updates-", dir=output) as temporary:
        work = Path(temporary)
        staged = []
        for board in boards:
            variants = list(kernel.DTBS_1004) if board == "1004" and resolved_1004 == "all" else [resolved_1004] if board == "1004" else ["none"]
            prepared = prepare_build(kernel_output, kernel_source, board, variants, work)
            tpl = templates.get(board, templates["default"])
            for variant in variants:
                if args.format in ("tar", "all"):
                    archive = assemble(prepared, variant, work, kernel_source, date, tpl)
                    staged.extend((archive, archive.with_name(archive.name + ".sha256")))
                if args.format in ("deb", "all"):
                    deb = assemble_custom_deb(prepared, variant, work, date, args.maintainer)
                    staged.extend((deb, deb.with_name(deb.name + ".sha256")))
        for source in staged:
            output_path(output / source.name)
        for source in staged:
            os.replace(source, output / source.name)
        print(json.dumps({
            "output": str(output),
            "archives": [source.name for source in staged if source.name.endswith(".tar.gz")],
            "debs": [source.name for source in staged if source.name.endswith(".deb")],
        }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.CalledProcessError) as error:
        print(f"updates: {error}", file=sys.stderr)
        raise SystemExit(1)
