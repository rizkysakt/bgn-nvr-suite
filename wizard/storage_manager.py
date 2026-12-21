"""Smart Cross-Platform Storage Pool Discovery, Safety Classifier & Provisioning Engine.

Detects:
1. Active Tier 1 & Tier 2+ NVR recording pools.
2. Mounted data partitions/drives with unused capacity (1-click non-destructive enroll).
3. Unmounted formatted partitions (e.g., NTFS Data D: or ext4 partitions -> safe non-destructive mount + fstab nofail).
4. Unformatted raw partitions & unallocated disk gaps (guided dry-run create + format + mount with strict OS protection).
5. Protected OS/EFI/Swap/Recovery partitions (strictly locked against destructive actions).
"""
from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil

from wizard.db import BASE_DIR, load_policy

_PROTECTED_MOUNTS = {"/", "/boot", "/boot/efi", "/boot/grub", "[SWAP]", "/usr", "/var", "/etc", "/snap"}
_PROTECTED_PARTTYPE_PREFIXES = (
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",  # EFI System
    "e3c9e316-0b5c-4db8-817d-f92df00215ae",  # Microsoft Reserved (MSR)
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac",  # Windows Recovery
    "21686148-6449-6e6f-744e-656564454649",  # BIOS boot
)
_PROTECTED_LABEL_KEYWORDS = ("efi", "esp", "system reserved", "recovery", "winre", "boot", "ventoy", "vtoyefi")
_OS_HINT_KEYWORDS = ("windows", "os", "root-a", "root-b", "ubuntu", "debian", "oem")


def _bytes_to_gb(val: int | float | None) -> float:
    if not val:
        return 0.0
    return round(float(val) / (1024.0**3), 2)


def _normalize_path_str(p: str) -> str:
    try:
        return str(Path(p).resolve())
    except Exception:
        return p.strip()


def _is_same_or_subpath(child: str, parent: str) -> bool:
    if not child or not parent:
        return False
    # Handle Windows drive-letter paths cleanly even when evaluated cross-platform
    if re.match(r"^[A-Za-z]:[/\\]", child) or re.match(r"^[A-Za-z]:[/\\]", parent):
        c_win = child.replace("/", "\\").rstrip("\\").lower()
        p_win = parent.replace("/", "\\").rstrip("\\").lower()
        return c_win == p_win or c_win.startswith(p_win + "\\")
    c = _normalize_path_str(child)
    p = _normalize_path_str(parent)
    if p == "/":
        return c == "/"
    return c == p or c.startswith(p.rstrip("/\\") + os.sep)


def _load_nvr_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (BASE_DIR / "nvr_config.json")
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_nvr_config(cfg: dict[str, Any], config_path: Path | None = None) -> Path:
    path = config_path or (BASE_DIR / "nvr_config.json")
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _classify_linux_partition(
    node: dict[str, Any],
    parent_disk: dict[str, Any],
    active_tier1_dir: str,
    active_overflow_dirs: list[str],
    min_pool_gb: float,
) -> dict[str, Any] | None:
    """Classify a single lsblk partition node with strict OS/safety guardrails."""
    ptype = str(node.get("type") or "").lower()
    if ptype not in ("part", "disk"):
        return None

    size_bytes = int(node.get("size") or 0)
    size_gb = _bytes_to_gb(size_bytes)
    # Ignore MBR extended container wrappers (512B / 1K) and tiny micro-partitions
    if size_bytes < 1024 * 1024 * 64:
        return None

    dev_path = str(node.get("path") or f"/dev/{node.get('name', '')}")
    fstype = str(node.get("fstype") or "").strip().lower()
    label = str(node.get("label") or "").strip()
    partlabel = str(node.get("partlabel") or "").strip()
    parttype = str(node.get("parttype") or "").strip().lower()
    uuid = str(node.get("uuid") or "").strip()
    mountpoint = str(node.get("mountpoint") or "").strip()
    if not mountpoint and isinstance(node.get("mountpoints"), list):
        mps = [m for m in node["mountpoints"] if m]
        mountpoint = str(mps[0]) if mps else ""

    rm_flag = bool(node.get("rm") or parent_disk.get("rm"))
    tran = str(node.get("tran") or parent_disk.get("tran") or "").lower()
    is_removable = rm_flag or tran == "usb"

    free_gb = size_gb
    used_percent = 0.0
    if mountpoint and Path(mountpoint).exists():
        try:
            u = shutil.disk_usage(mountpoint)
            free_gb = _bytes_to_gb(u.free)
            used_percent = round((u.used / u.total) * 100.0, 1) if u.total else 0.0
        except OSError:
            pass

    labels_combined = f"{label} {partlabel}".lower()

    # Check if already actively used by Tier 1 or Tier 2+
    if mountpoint and active_tier1_dir and _is_same_or_subpath(active_tier1_dir, mountpoint):
        return {
            "id": dev_path,
            "device": dev_path,
            "disk": str(parent_disk.get("path") or f"/dev/{parent_disk.get('name', '')}"),
            "fstype": fstype or "unknown",
            "label": label,
            "uuid": uuid,
            "mountpoint": mountpoint,
            "size_gb": size_gb,
            "free_gb": free_gb,
            "used_percent": used_percent,
            "removable": is_removable,
            "tran": tran or "sata",
            "category": "active_tier1",
            "action": "none",
            "safe": True,
            "reason": f"Aktif sebagai Tier 1 Utama ({active_tier1_dir}).",
        }

    for ov in active_overflow_dirs:
        if mountpoint and _is_same_or_subpath(ov, mountpoint):
            return {
                "id": dev_path,
                "device": dev_path,
                "disk": str(parent_disk.get("path") or f"/dev/{parent_disk.get('name', '')}"),
                "fstype": fstype or "unknown",
                "label": label,
                "uuid": uuid,
                "mountpoint": mountpoint,
                "size_gb": size_gb,
                "free_gb": free_gb,
                "used_percent": used_percent,
                "removable": is_removable,
                "tran": tran or "sata",
                "category": "active_overflow",
                "action": "none",
                "safe": True,
                "reason": f"Aktif sebagai Tier 2+ Overflow ({ov}).",
            }

    # Strict protection for OS / EFI / Swap / Recovery / Installer media
    is_protected = (
        mountpoint in _PROTECTED_MOUNTS
        or fstype in ("swap", "squashfs", "iso9660")
        or any(parttype.startswith(p) for p in _PROTECTED_PARTTYPE_PREFIXES)
        or parttype in ("0x5", "0xf", "0x82", "0xef")
        or any(kw in labels_combined for kw in _PROTECTED_LABEL_KEYWORDS)
        or (fstype == "vfat" and size_gb <= 2.0)
    )
    if is_protected:
        return {
            "id": dev_path,
            "device": dev_path,
            "disk": str(parent_disk.get("path") or f"/dev/{parent_disk.get('name', '')}"),
            "fstype": fstype or "system",
            "label": label or partlabel,
            "uuid": uuid,
            "mountpoint": mountpoint,
            "size_gb": size_gb,
            "free_gb": free_gb,
            "used_percent": used_percent,
            "removable": is_removable,
            "tran": tran or "sata",
            "category": "protected_system",
            "action": "locked",
            "safe": False,
            "reason": "Partisi sistem/OS/EFI/Swap/Installer — dikunci agar tidak merusak boot.",
        }

    # Ignore tiny partitions below minimum threshold
    if size_gb < min_pool_gb:
        return None

    # Unformatted raw partition
    if not fstype:
        return {
            "id": dev_path,
            "device": dev_path,
            "disk": str(parent_disk.get("path") or f"/dev/{parent_disk.get('name', '')}"),
            "fstype": "unformatted",
            "label": label or partlabel,
            "uuid": uuid,
            "mountpoint": "",
            "size_gb": size_gb,
            "free_gb": size_gb,
            "used_percent": 0.0,
            "removable": is_removable,
            "tran": tran or "sata",
            "category": "unformatted_partition",
            "action": "format_and_mount",
            "safe": True,
            "warning": "Partisi belum diformat — memformat akan menghapus data mentah pada partisi ini saja.",
            "reason": f"Partisi belum diformat ({size_gb:.1f} GiB) — siap diformat ext4 & dijadikan Tier 2 Overflow.",
        }

    # Mounted data partition with free space
    if mountpoint:
        if free_gb < min_pool_gb:
            return None
        warn = "Media USB/Removable — gunakan hanya jika HDD eksternal permanen." if is_removable else ""
        return {
            "id": dev_path,
            "device": dev_path,
            "disk": str(parent_disk.get("path") or f"/dev/{parent_disk.get('name', '')}"),
            "fstype": fstype,
            "label": label,
            "uuid": uuid,
            "mountpoint": mountpoint,
            "size_gb": size_gb,
            "free_gb": free_gb,
            "used_percent": used_percent,
            "removable": is_removable,
            "tran": tran or "sata",
            "category": "ready_mounted",
            "action": "enroll_dir",
            "safe": True,
            "warning": warn,
            "reason": f"Sudah ter-mount di {mountpoint} dengan {free_gb:.1f} GiB kosong — 1-klik daftar sebagai Overflow (non-destruktif).",
        }

    # Unmounted formatted partition (e.g., sda5 NTFS Data D: 69.3 GiB!)
    os_hint = any(kw in labels_combined for kw in _OS_HINT_KEYWORDS)
    warn_parts = []
    if fstype == "ntfs":
        warn_parts.append("Partisi NTFS (Windows): gunakan mount non-destruktif + matikan Fast Startup Windows jika dual-boot.")
    if os_hint:
        warn_parts.append("Label mirip partisi OS — pastikan ini partisi Data, bukan sistem operasi.")
    if is_removable:
        warn_parts.append("Media USB/Removable — pastikan terpasang permanen.")
    return {
        "id": dev_path,
        "device": dev_path,
        "disk": str(parent_disk.get("path") or f"/dev/{parent_disk.get('name', '')}"),
        "fstype": fstype,
        "label": label or partlabel,
        "uuid": uuid,
        "mountpoint": "",
        "size_gb": size_gb,
        "free_gb": size_gb,
        "used_percent": 0.0,
        "removable": is_removable,
        "tran": tran or "sata",
        "category": "unmounted_partition",
        "action": "mount_overflow",
        "safe": True,
        "warning": " ".join(warn_parts),
        "reason": f"Partisi {fstype.upper()} ({size_gb:.1f} GiB) belum ter-mount — siap di-mount aman (nofail, tanpa format) sebagai Tier 2 Overflow.",
    }


def parse_parted_free_output(disk_path: str, parted_output: str, min_pool_gb: float) -> list[dict[str, Any]]:
    """Parse `parted -ms <disk> unit B print free` to detect raw unallocated disk space gaps."""
    gaps: list[dict[str, Any]] = []
    for line in parted_output.splitlines():
        parts = line.strip().rstrip(";").split(":")
        if len(parts) >= 5 and parts[4].strip().lower() == "free":
            try:
                start_b = int(parts[1].rstrip("B"))
                end_b = int(parts[2].rstrip("B"))
                size_b = int(parts[3].rstrip("B"))
            except ValueError:
                continue
            size_gb = _bytes_to_gb(size_b)
            if size_gb >= min_pool_gb:
                gaps.append(
                    {
                        "id": f"unallocated:{disk_path}:{start_b}-{end_b}",
                        "device": disk_path,
                        "disk": disk_path,
                        "fstype": "unallocated",
                        "label": "Ruang Kosong Belum Dipartisi",
                        "uuid": "",
                        "mountpoint": "",
                        "start_bytes": start_b,
                        "end_bytes": end_b,
                        "size_gb": size_gb,
                        "free_gb": size_gb,
                        "used_percent": 0.0,
                        "removable": False,
                        "tran": "internal",
                        "category": "unallocated_space",
                        "action": "create_partition",
                        "safe": True,
                        "warning": "Membuat partisi baru di ruang unallocated tidak menyentuh partisi yang sudah ada, namun membutuhkan hak sudo.",
                        "reason": f"Ruang disk unallocated {size_gb:.1f} GiB pada {disk_path} — dapat dibuat partisi ext4 baru untuk Tier 2 Overflow.",
                    }
                )
    return gaps


def parse_lsblk_inventory(
    lsblk_data: dict[str, Any],
    active_tier1_dir: str,
    active_overflow_dirs: list[str],
    min_pool_gb: float,
    unallocated_gaps: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Classify all block devices from lsblk JSON + optional parted free gaps."""
    items: list[dict[str, Any]] = []

    def walk(node: dict[str, Any], parent_disk: dict[str, Any]):
        classified = _classify_linux_partition(node, parent_disk, active_tier1_dir, active_overflow_dirs, min_pool_gb)
        if classified:
            items.append(classified)
        for child in node.get("children") or []:
            walk(child, parent_disk)

    for dev in lsblk_data.get("blockdevices") or []:
        dtype = str(dev.get("type") or "").lower()
        if dtype != "disk":
            continue
        children = dev.get("children") or []
        if not children:
            # Whole disk without partition table: if already formatted or mounted (e.g. VM /dev/sdb ext4 -> /mnt/data),
            # classify it via standard partition logic so active Tier 1/2 disks are NEVER flagged as unformatted!
            fstype = str(dev.get("fstype") or "").strip().lower()
            mountpoint = str(dev.get("mountpoint") or "").strip()
            if fstype or mountpoint:
                classified = _classify_linux_partition(dev, dev, active_tier1_dir, active_overflow_dirs, min_pool_gb)
                if classified:
                    items.append(classified)
                continue
            # Whole raw unformatted disk (e.g. brand-new HDD 2 TB attached via USB/SATA!)
            size_gb = _bytes_to_gb(dev.get("size"))
            if size_gb >= min_pool_gb:
                dev_path = str(dev.get("path") or f"/dev/{dev.get('name', '')}")
                is_rm = bool(dev.get("rm")) or str(dev.get("tran") or "").lower() == "usb"
                items.append(
                    {
                        "id": dev_path,
                        "device": dev_path,
                        "disk": dev_path,
                        "fstype": "raw_disk",
                        "label": str(dev.get("label") or "Disk Baru Belum Dipartisi"),
                        "uuid": str(dev.get("uuid") or ""),
                        "mountpoint": "",
                        "size_gb": size_gb,
                        "free_gb": size_gb,
                        "used_percent": 0.0,
                        "removable": is_rm,
                        "tran": str(dev.get("tran") or "sata"),
                        "category": "unformatted_partition",
                        "action": "format_and_mount",
                        "safe": True,
                        "warning": "Disk kosong tanpa partisi — siap dibuat tabel GPT + ext4 sebagai Pool Rekaman NVR.",
                        "reason": f"Disk baru utuh ({size_gb:.1f} GiB) belum dipartisi/diformat.",
                    }
                )
        else:
            for child in children:
                walk(child, dev)

    if unallocated_gaps:
        items.extend(unallocated_gaps)
    return items


def _scan_linux_storage(
    active_tier1_dir: str,
    active_overflow_dirs: list[str],
    min_pool_gb: float,
) -> list[dict[str, Any]]:
    cmd = [
        "lsblk",
        "-J",
        "-b",
        "-o",
        "NAME,KNAME,PATH,SIZE,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINT,PARTTYPE,PARTLABEL,RM,TRAN",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
    if res.returncode != 0:
        return []
    data = json.loads(res.stdout)

    # Try non-interactive parted scan for unallocated gaps when permitted (root or readable block dev)
    gaps: list[dict[str, Any]] = []
    if shutil.which("parted") and os.geteuid() == 0:
        for dev in data.get("blockdevices") or []:
            if str(dev.get("type") or "").lower() == "disk":
                disk_path = str(dev.get("path") or f"/dev/{dev.get('name', '')}")
                p = subprocess.run(
                    ["parted", "-ms", disk_path, "unit", "B", "print", "free"],
                    capture_output=True,
                    text=True,
                    timeout=6,
                )
                if p.returncode == 0:
                    gaps.extend(parse_parted_free_output(disk_path, p.stdout, min_pool_gb))

    return parse_lsblk_inventory(data, active_tier1_dir, active_overflow_dirs, min_pool_gb, gaps)


def parse_windows_storage_json(
    volumes: list[dict[str, Any]],
    disks: list[dict[str, Any]],
    active_tier1_dir: str,
    active_overflow_dirs: list[str],
    min_pool_gb: float,
) -> list[dict[str, Any]]:
    """Classify Windows volumes & unallocated disk extents from PowerShell JSON."""
    items: list[dict[str, Any]] = []
    sys_drive = os.environ.get("SystemDrive", "C:").upper().rstrip("\\")

    for vol in volumes:
        letter = str(vol.get("DriveLetter") or "").strip().upper()
        mount = f"{letter}:\\" if letter else ""
        size_gb = _bytes_to_gb(vol.get("Size"))
        free_gb = _bytes_to_gb(vol.get("SizeRemaining"))
        fstype = str(vol.get("FileSystem") or "").lower()
        label = str(vol.get("FileSystemLabel") or "")
        used_pct = round(((size_gb - free_gb) / size_gb) * 100.0, 1) if size_gb > 0 else 0.0

        if size_gb < min_pool_gb and not mount:
            continue

        if mount and _is_same_or_subpath(active_tier1_dir, mount):
            cat, action, safe, reason = "active_tier1", "none", True, f"Aktif sebagai Tier 1 Utama ({active_tier1_dir})."
        elif mount and any(_is_same_or_subpath(ov, mount) for ov in active_overflow_dirs):
            cat, action, safe, reason = "active_overflow", "none", True, "Aktif sebagai Tier 2+ Overflow."
        elif letter == sys_drive.rstrip(":") or any(k in label.lower() for k in _PROTECTED_LABEL_KEYWORDS):
            cat, action, safe, reason = "protected_system", "locked", False, "Drive Sistem Windows — dikunci."
        elif not mount:
            cat, action, safe, reason = (
                "unmounted_partition",
                "mount_overflow",
                True,
                f"Volume {fstype.upper()} ({size_gb:.1f} GiB) belum memiliki Drive Letter.",
            )
        elif free_gb >= min_pool_gb:
            cat, action, safe, reason = (
                "ready_mounted",
                "enroll_dir",
                True,
                f"Drive {mount} memiliki {free_gb:.1f} GiB kosong — 1-klik jadikan Tier 2 Overflow (non-destruktif).",
            )
        else:
            continue

        items.append(
            {
                "id": mount or f"vol:{label or size_gb}",
                "device": mount or f"Volume({label})",
                "disk": f"Disk {vol.get('DiskNumber', '?')}",
                "fstype": fstype or "ntfs",
                "label": label,
                "uuid": str(vol.get("UniqueId") or ""),
                "mountpoint": mount,
                "size_gb": size_gb,
                "free_gb": free_gb,
                "used_percent": used_pct,
                "removable": str(vol.get("DriveType") or "").lower() == "removable",
                "tran": str(vol.get("DriveType") or "fixed").lower(),
                "category": cat,
                "action": action,
                "safe": safe,
                "warning": "",
                "reason": reason,
            }
        )

    for dsk in disks:
        unalloc_gb = _bytes_to_gb(dsk.get("LargestFreeExtent"))
        if unalloc_gb >= min_pool_gb:
            dnum = dsk.get("Number", 0)
            items.append(
                {
                    "id": f"unallocated:disk{dnum}",
                    "device": f"Disk {dnum}",
                    "disk": f"Disk {dnum}",
                    "fstype": "unallocated",
                    "label": str(dsk.get("FriendlyName") or f"Disk {dnum} Unallocated"),
                    "uuid": "",
                    "mountpoint": "",
                    "size_gb": unalloc_gb,
                    "free_gb": unalloc_gb,
                    "used_percent": 0.0,
                    "removable": False,
                    "tran": str(dsk.get("BusType") or "sata").lower(),
                    "category": "unallocated_space",
                    "action": "create_partition",
                    "safe": True,
                    "warning": "Membuat partisi NTFS baru pada ruang unallocated membutuhkan PowerShell Administrator.",
                    "reason": f"Ruang disk unallocated {unalloc_gb:.1f} GiB pada Disk {dnum} siap dijadikan drive Overflow.",
                }
            )
    return items


def _scan_windows_storage(
    active_tier1_dir: str,
    active_overflow_dirs: list[str],
    min_pool_gb: float,
) -> list[dict[str, Any]]:
    ps_script = (
        "$v = @(Get-Volume | Select-Object DriveLetter,FileSystemLabel,FileSystem,DriveType,Size,SizeRemaining,UniqueId);"
        "$d = @(Get-Disk | Select-Object Number,FriendlyName,BusType,Size,LargestFreeExtent);"
        "@{volumes=$v;disks=$d} | ConvertTo-Json -Depth 4"
    )
    try:
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], capture_output=True, text=True, timeout=12)
        if res.returncode == 0 and res.stdout.strip():
            payload = json.loads(res.stdout)
            return parse_windows_storage_json(
                payload.get("volumes") or [],
                payload.get("disks") or [],
                active_tier1_dir,
                active_overflow_dirs,
                min_pool_gb,
            )
    except Exception:
        pass
    # Fallback via psutil if PowerShell restricted
    vols = []
    for p in psutil.disk_partitions(all=False):
        try:
            u = psutil.disk_usage(p.mountpoint)
            vols.append(
                {
                    "DriveLetter": p.device.rstrip(":\\"),
                    "FileSystem": p.fstype,
                    "Size": u.total,
                    "SizeRemaining": u.free,
                    "DriveType": "Fixed",
                }
            )
        except OSError:
            continue
    return parse_windows_storage_json(vols, [], active_tier1_dir, active_overflow_dirs, min_pool_gb)


def scan_storage_pool(
    record_dir: str | None = None,
    overflow_dirs: list[str] | None = None,
    camera_count: int = 12,
    priority_count: int = 8,
    stream_profile: str = "main",
    config_path: Path | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Full smart storage scan + dynamic multi-tier retention projection."""
    policy = load_policy(policy_path)
    sm = policy["storage_model"]
    min_pool_gb = float(sm["min_pool_candidate_gb"])
    comp_factor = float(sm["archive_compression_factor"])
    usable_ratio = float(sm["cleanup_trigger_percent"]) / 100.0

    cfg = _load_nvr_config(config_path)
    tier1_dir = record_dir or cfg.get("record_dir") or ("C:\\bgn_rekaman" if platform.system() == "Windows" else "/mnt/data/rekaman_cctv")
    ov_dirs = overflow_dirs if overflow_dirs is not None else list(cfg.get("overflow_dirs") or [])

    if platform.system() == "Windows":
        items = _scan_windows_storage(tier1_dir, ov_dirs, min_pool_gb)
    else:
        items = _scan_linux_storage(tier1_dir, ov_dirs, min_pool_gb)

    candidates = [
        it
        for it in items
        if it["category"] in ("ready_mounted", "unmounted_partition", "unformatted_partition", "unallocated_space")
    ]
    active_tiers = [it for it in items if it["category"] in ("active_tier1", "active_overflow")]
    protected = [it for it in items if it["category"] == "protected_system"]

    # Compute current free space on active tier1 + overflow dirs
    tier1_free = 0.0
    t1_probe = Path(tier1_dir)
    if not t1_probe.exists():
        t1_probe = t1_probe.parent if t1_probe.parent.exists() else Path("/")
    try:
        tier1_free = _bytes_to_gb(shutil.disk_usage(t1_probe).free)
    except OSError:
        pass

    tier2_free = 0.0
    for ov in ov_dirs:
        p = Path(ov)
        if p.exists():
            try:
                tier2_free += _bytes_to_gb(shutil.disk_usage(p).free)
            except OSError:
                pass

    # Retention math from policy_state.json (Zero Magic Numbers)
    kbps = float(sm["mainstream_kbps"]) if stream_profile == "main" else float(sm["substream_kbps"])
    gb_per_cam_day = (kbps * 1000.0 / 8.0 * 86400.0) / (1024.0**3)
    sub_gb_per_cam_day = (float(sm["substream_kbps"]) * 1000.0 / 8.0 * 86400.0) / (1024.0**3)
    ondemand = max(0, camera_count - priority_count)
    eff_cams = max(1.0, priority_count + ondemand * float(sm["ondemand_activity_ratio"]))
    daily_gb = eff_cams * gb_per_cam_day
    daily_sub_gb = eff_cams * sub_gb_per_cam_day

    current_eff_gb = (tier1_free + tier2_free * comp_factor) * usable_ratio
    current_days = round(current_eff_gb / daily_gb, 1) if daily_gb > 0 else 0.0

    # Potential extra space from internal (non-removable) unused candidates
    internal_unused_gb = round(sum(c["free_gb"] for c in candidates if not c.get("removable")), 1)
    all_unused_gb = round(sum(c["free_gb"] for c in candidates), 1)
    projected_eff_gb = round((tier1_free + (tier2_free + internal_unused_gb) * comp_factor) * usable_ratio, 1)
    projected_days_current = round(projected_eff_gb / daily_gb, 1) if daily_gb > 0 else 0.0
    projected_days_sub = round(projected_eff_gb / daily_sub_gb, 1) if daily_sub_gb > 0 else 0.0

    return {
        "os": platform.system(),
        "tier1_dir": tier1_dir,
        "overflow_dirs": ov_dirs,
        "tier1_free_gb": tier1_free,
        "tier2_free_gb": round(tier2_free, 2),
        "current_effective_gb": round(current_eff_gb, 1),
        "current_est_days": current_days,
        "unused_internal_gb": internal_unused_gb,
        "unused_total_gb": all_unused_gb,
        "projected_effective_gb": projected_eff_gb,
        "projected_est_days_active": projected_days_current,
        "projected_est_days_substream": projected_days_sub,
        "archive_compression_factor": comp_factor,
        "active_tiers": active_tiers,
        "candidates": candidates,
        "protected": protected,
        "all_items": items,
    }


def build_storage_action_plan(
    action: str,
    target: str,
    mountpoint: str = "",
    fstype: str = "ext4",
    label: str = "bgn-overflow",
    start_bytes: int | None = None,
    end_bytes: int | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Generate a safe, inspectable dry-run provisioning plan with strict guardrails."""
    policy = load_policy(policy_path)
    subdir = policy["storage_model"]["overflow_subdir"]
    mount_base = policy["storage_model"]["overflow_mount_base"]

    if action == "enroll_dir":
        base = Path(target)
        ov_path = base / subdir if base.name != subdir else base
        return {
            "ok": True,
            "action": action,
            "destructive": False,
            "target": str(target),
            "overflow_dir": str(ov_path),
            "summary": f"Daftarkan folder '{ov_path}' sebagai Tier 2+ Overflow di nvr_config.json (100% non-destruktif, tanpa format).",
            "commands": [f"mkdir -p {shlex.quote(str(ov_path))}"],
        }

    if platform.system() != "Linux":
        return {
            "ok": False,
            "action": action,
            "destructive": action in ("format_and_mount", "create_partition"),
            "summary": "Untuk Windows, gunakan Disk Management / PowerShell Administrator untuk menetapkan Drive Letter lalu pilih aksi 'enroll_dir'.",
            "commands": [],
        }

    if not re.match(r"^/dev/[a-zA-Z0-9_-]+$", target):
        return {"ok": False, "error": f"Nama device tidak valid: {target}"}

    safe_mp = mountpoint.strip() or mount_base
    if not re.match(r"^/mnt/[a-zA-Z0-9_/-]+$", safe_mp):
        return {"ok": False, "error": f"Mountpoint harus berada di bawah /mnt/ (diterima: {safe_mp})"}

    ov_path = f"{safe_mp.rstrip('/')}/{subdir}"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    q_dev = shlex.quote(target)
    q_mp = shlex.quote(safe_mp)
    q_ov = shlex.quote(ov_path)
    q_lbl = shlex.quote(re.sub(r"[^A-Za-z0-9_-]", "", label)[:14] or "bgn-overflow")

    if action == "mount_overflow":
        fs_opt = "ntfs-3g" if fstype.lower() == "ntfs" else "auto"
        fstab_opts = "defaults,nofail,uid=1000,gid=1000" if fs_opt == "ntfs-3g" else "defaults,nofail"
        cmds = [
            f"sudo cp /etc/fstab /etc/fstab.bak.{ts}",
            f"sudo mkdir -p {q_mp}",
            f"sudo mount {q_dev} {q_mp}",
            f'UUID=$(sudo blkid -s UUID -o value {q_dev}) && grep -q "$UUID" /etc/fstab || echo "UUID=$UUID {safe_mp} {fs_opt} {fstab_opts} 0 2" | sudo tee -a /etc/fstab',
            f"sudo mkdir -p {q_ov}",
        ]
        return {
            "ok": True,
            "action": action,
            "destructive": False,
            "target": target,
            "mountpoint": safe_mp,
            "overflow_dir": ov_path,
            "fstab_backup": f"/etc/fstab.bak.{ts}",
            "summary": f"Mount NON-DESTRUKTIF partisi {target} ke {safe_mp} (backup /etc/fstab + opsi nofail aman dual-boot) dan aktifkan {ov_path}.",
            "commands": cmds,
        }

    if action == "format_and_mount":
        cmds = [
            f"sudo cp /etc/fstab /etc/fstab.bak.{ts}",
            f"sudo mkfs.ext4 -F -L {q_lbl} {q_dev}",
            f"sudo mkdir -p {q_mp}",
            f"sudo mount {q_dev} {q_mp}",
            f'UUID=$(sudo blkid -s UUID -o value {q_dev}) && echo "UUID=$UUID {safe_mp} ext4 defaults,nofail 0 2" | sudo tee -a /etc/fstab',
            f"sudo mkdir -p {q_ov}",
        ]
        return {
            "ok": True,
            "action": action,
            "destructive": True,
            "target": target,
            "mountpoint": safe_mp,
            "overflow_dir": ov_path,
            "fstab_backup": f"/etc/fstab.bak.{ts}",
            "summary": f"PERINGATAN: Format partisi kosong {target} menjadi ext4 (label {label}), mount permanen (nofail) ke {safe_mp}, dan aktifkan {ov_path}.",
            "commands": cmds,
        }

    if action == "create_partition":
        if start_bytes is None or end_bytes is None or end_bytes <= start_bytes:
            return {"ok": False, "error": "start_bytes dan end_bytes wajib valid untuk create_partition."}
        cmds = [
            f"sudo cp /etc/fstab /etc/fstab.bak.{ts}",
            f"sudo parted -s {q_dev} unit B mkpart primary ext4 {int(start_bytes)} {int(end_bytes)}",
            f"sudo partprobe {q_dev}",
        ]
        return {
            "ok": True,
            "action": action,
            "destructive": True,
            "target": target,
            "mountpoint": safe_mp,
            "overflow_dir": ov_path,
            "fstab_backup": f"/etc/fstab.bak.{ts}",
            "summary": f"Buat partisi baru pada ruang unallocated {target} ({_bytes_to_gb(end_bytes - start_bytes):.1f} GiB), lalu lanjutkan format & mount ke {safe_mp}.",
            "commands": cmds,
        }

    return {"ok": False, "error": f"Aksi penyimpanan tidak dikenal: {action}"}


def enroll_overflow_directory(
    directory: str,
    config_path: Path | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Non-destructively enroll an existing mounted directory into nvr_config.json overflow_dirs."""
    policy = load_policy(policy_path)
    subdir = policy["storage_model"]["overflow_subdir"]
    base = Path(directory.strip())
    if not base.exists() or not base.is_dir():
        return {"ok": False, "error": f"Direktori '{directory}' tidak ditemukan atau belum ter-mount."}

    ov_path = base if base.name == subdir else (base / subdir)
    try:
        ov_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"Tidak bisa membuat folder '{ov_path}': {exc}"}

    cfg = _load_nvr_config(config_path)
    existing = list(cfg.get("overflow_dirs") or [])
    ov_str = str(ov_path.resolve())
    if ov_str not in existing:
        existing.append(ov_str)
    cfg["overflow_dirs"] = existing
    saved_path = _save_nvr_config(cfg, config_path)
    return {
        "ok": True,
        "overflow_dir": ov_str,
        "overflow_dirs": existing,
        "config_file": str(saved_path),
    }
