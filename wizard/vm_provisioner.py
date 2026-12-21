"""Pure-Python Cloud-Init & ISO-9660/Joliet (cidata) Provisioner for Windows Auto-VM Bridged Gateway.

Zero external dependencies (works on bare Python 3.10+ on Windows & Linux without genisoimage/mkisofs).
Generates:
1. Valid `#cloud-config` `user-data` & `meta-data` for Ubuntu 24.04 LTS Server Cloud Image.
2. Standards-compliant ISO-9660 + Joliet (UCS-2 Level 3) `seed.iso` with volume label `cidata`,
   optionally bundling a clean `suite.zip` payload directly inside the ISO (no Guest Additions needed!).
3. Deterministic locally-administered MAC address for zero-config ARP IP lookup on Windows hosts.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import re
import shlex
import struct
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from wizard.db import BASE_DIR, load_policy

SECTOR_SIZE = 2048
_SKIP_SUITE_DIRS = {".venv", ".git", ".pytest_cache", "__pycache__", "cache", "data", "reports"}
_SKIP_SUITE_EXTS = {".pyc", ".ova", ".vdi", ".vmdk", ".iso", ".db", ".db-wal", ".db-shm"}


def _both16(val: int) -> bytes:
    return struct.pack("<H", val) + struct.pack(">H", val)


def _both32(val: int) -> bytes:
    return struct.pack("<I", val) + struct.pack(">I", val)


def _iso_dir_timestamp(dt: datetime) -> bytes:
    return bytes([
        max(0, min(255, dt.year - 1900)),
        dt.month,
        dt.day,
        dt.hour,
        dt.minute,
        dt.second,
        0,  # GMT offset in 15-min intervals
    ])


def _iso_pvd_timestamp(dt: datetime) -> bytes:
    return dt.strftime("%Y%m%d%H%M%S00").encode("ascii") + b"\x00"


def _ascii_pad(text: str, length: int) -> bytes:
    raw = text.encode("ascii", errors="ignore")[:length]
    return raw.ljust(length, b" ")


def _utf16be_pad(text: str, byte_length: int) -> bytes:
    max_chars = byte_length // 2
    padded = text[:max_chars].ljust(max_chars, " ")
    return padded.encode("utf-16-be")


def _to_iso_l1_name(filename: str) -> str:
    """Convert filename to valid ECMA-119 Level 1 d-character name (8.3 uppercase) with `;1`."""
    upper = filename.upper()
    if "." in upper:
        stem, ext = upper.rsplit(".", 1)
    else:
        stem, ext = upper, ""
    clean_stem = re.sub(r"[^A-Z0-9_]", "_", stem)[:8] or "FILE"
    clean_ext = re.sub(r"[^A-Z0-9_]", "_", ext)[:3]
    return f"{clean_stem}.{clean_ext};1" if clean_ext else f"{clean_stem}.;1"


def _make_dir_record(
    ident: bytes,
    lba: int,
    size: int,
    dt: datetime,
    is_dir: bool = False,
) -> bytes:
    flags = 0x02 if is_dir else 0x00
    body = bytearray()
    body.append(0)  # placeholder for length
    body.append(0)  # extended attribute length
    body.extend(_both32(lba))
    body.extend(_both32(size))
    body.extend(_iso_dir_timestamp(dt))
    body.append(flags)
    body.append(0)  # file unit size
    body.append(0)  # interleave gap
    body.extend(_both16(1))  # volume sequence number
    body.append(len(ident))
    body.extend(ident)
    if len(body) % 2 == 1:
        body.append(0)
    body[0] = len(body)
    return bytes(body)


def _make_path_table(root_lba: int, big_endian: bool) -> bytes:
    fmt_lba = ">I" if big_endian else "<I"
    fmt_par = ">H" if big_endian else "<H"
    rec = bytes([1, 0]) + struct.pack(fmt_lba, root_lba) + struct.pack(fmt_par, 1) + b"\x00\x00"
    return rec.ljust(SECTOR_SIZE, b"\x00")


def _build_volume_descriptor(
    vd_type: int,
    volume_id: str,
    total_sectors: int,
    l_table_lba: int,
    m_table_lba: int,
    root_record: bytes,
    dt: datetime,
    joliet: bool = False,
) -> bytes:
    buf = bytearray(SECTOR_SIZE)
    buf[0] = vd_type
    buf[1:6] = b"CD001"
    buf[6] = 1
    buf[7] = 0
    if joliet:
        buf[8:40] = _utf16be_pad("LINUX", 32)
        buf[40:72] = _utf16be_pad(volume_id, 32)
        buf[88:91] = b"%/E"  # Joliet UCS-2 Level 3 escape sequence
        buf[190:318] = _utf16be_pad("", 128)
        buf[318:446] = _utf16be_pad("BGN NVR SUITE", 128)
        buf[446:574] = _utf16be_pad("BGN VM PROVISIONER", 128)
        buf[574:702] = _utf16be_pad("BGN NVR SUITE", 128)
        buf[702:739] = b"\x00" * 37
        buf[739:776] = b"\x00" * 37
        buf[776:813] = b"\x00" * 37
    else:
        buf[8:40] = _ascii_pad("LINUX", 32)
        buf[40:72] = _ascii_pad(volume_id, 32)
        buf[190:318] = _ascii_pad("", 128)
        buf[318:446] = _ascii_pad("BGN NVR SUITE", 128)
        buf[446:574] = _ascii_pad("BGN VM PROVISIONER", 128)
        buf[574:702] = _ascii_pad("BGN NVR SUITE", 128)
        buf[702:739] = _ascii_pad("", 37)
        buf[739:776] = _ascii_pad("", 37)
        buf[776:813] = _ascii_pad("", 37)

    buf[80:88] = _both32(total_sectors)
    buf[120:124] = _both16(1)  # volume set size
    buf[124:128] = _both16(1)  # volume seq num
    buf[128:132] = _both16(SECTOR_SIZE)
    buf[132:140] = _both32(10)  # path table size (root entry only)
    buf[140:144] = struct.pack("<I", l_table_lba)
    buf[148:152] = struct.pack(">I", m_table_lba)
    assert len(root_record) == 34
    buf[156:190] = root_record
    ts = _iso_pvd_timestamp(dt)
    buf[813:830] = ts
    buf[830:847] = ts
    buf[847:864] = b"0" * 16 + b"\x00"
    buf[864:881] = ts
    buf[881] = 1  # file structure version
    return bytes(buf)


def build_iso9660_joliet_bytes(files: dict[str, bytes], volume_id: str = "cidata") -> bytes:
    """Build a valid ISO-9660 + Joliet (UCS-2 Level 3) image with zero external binaries.

    Primary Volume Descriptor carries ASCII `volume_id` (recognized by Linux `blkid`), while
    Joliet SVD preserves exact lowercase/hyphenated filenames (`user-data`, `meta-data`, `suite.zip`).
    """
    if not files:
        raise ValueError("Minimal 1 file diperlukan untuk membuat ISO-9660.")

    dt = datetime.now(timezone.utc)

    # Fixed sector map for single-level root directory:
    # 0..15: System area | 16: PVD | 17: Joliet SVD | 18: VDST
    # 19: PVD L-Table | 20: PVD M-Table | 21: PVD Root Dir
    # 22: Joliet L-Table | 23: Joliet M-Table | 24: Joliet Root Dir
    # 25..: Contiguous file extents
    pvd_l_lba = 19
    pvd_m_lba = 20
    pvd_root_lba = 21
    jol_l_lba = 22
    jol_m_lba = 23
    jol_root_lba = 24
    next_lba = 25

    file_extents: list[dict[str, Any]] = []
    for name in sorted(files.keys()):
        if "/" in name or "\\" in name or not name.strip():
            raise ValueError(f"Nama file root ISO tidak valid: {name!r}")
        raw = files[name]
        sectors = max(1, math.ceil(len(raw) / SECTOR_SIZE))
        file_extents.append({
            "name": name,
            "l1_ident": _to_iso_l1_name(name).encode("ascii"),
            "jol_ident": f"{name};1".encode("utf-16-be"),
            "lba": next_lba,
            "size": len(raw),
            "sectors": sectors,
            "data": raw,
        })
        next_lba += sectors

    total_sectors = next_lba

    # Build PVD root directory (sorted by Level-1 ASCII identifier)
    pvd_dir = bytearray()
    pvd_dot = _make_dir_record(b"\x00", pvd_root_lba, SECTOR_SIZE, dt, is_dir=True)
    pvd_dotdot = _make_dir_record(b"\x01", pvd_root_lba, SECTOR_SIZE, dt, is_dir=True)
    pvd_dir.extend(pvd_dot)
    pvd_dir.extend(pvd_dotdot)
    for ext in sorted(file_extents, key=lambda x: x["l1_ident"]):
        pvd_dir.extend(_make_dir_record(ext["l1_ident"], ext["lba"], ext["size"], dt, is_dir=False))
    if len(pvd_dir) > SECTOR_SIZE:
        raise ValueError("Root directory PVD melebihi 1 sektor (terlalu banyak file).")
    pvd_dir_sector = bytes(pvd_dir).ljust(SECTOR_SIZE, b"\x00")

    # Build Joliet root directory (sorted by UTF-16BE identifier)
    jol_dir = bytearray()
    jol_dot = _make_dir_record(b"\x00", jol_root_lba, SECTOR_SIZE, dt, is_dir=True)
    jol_dotdot = _make_dir_record(b"\x01", jol_root_lba, SECTOR_SIZE, dt, is_dir=True)
    jol_dir.extend(jol_dot)
    jol_dir.extend(jol_dotdot)
    for ext in sorted(file_extents, key=lambda x: x["jol_ident"]):
        jol_dir.extend(_make_dir_record(ext["jol_ident"], ext["lba"], ext["size"], dt, is_dir=False))
    if len(jol_dir) > SECTOR_SIZE:
        raise ValueError("Root directory Joliet melebihi 1 sektor (terlalu banyak file).")
    jol_dir_sector = bytes(jol_dir).ljust(SECTOR_SIZE, b"\x00")

    pvd = _build_volume_descriptor(1, volume_id, total_sectors, pvd_l_lba, pvd_m_lba, pvd_dot, dt, joliet=False)
    svd = _build_volume_descriptor(2, volume_id, total_sectors, jol_l_lba, jol_m_lba, jol_dot, dt, joliet=True)
    vdst = b"\xffCD001\x01" + b"\x00" * (SECTOR_SIZE - 7)

    out = bytearray(16 * SECTOR_SIZE)
    out.extend(pvd)
    out.extend(svd)
    out.extend(vdst)
    out.extend(_make_path_table(pvd_root_lba, big_endian=False))
    out.extend(_make_path_table(pvd_root_lba, big_endian=True))
    out.extend(pvd_dir_sector)
    out.extend(_make_path_table(jol_root_lba, big_endian=False))
    out.extend(_make_path_table(jol_root_lba, big_endian=True))
    out.extend(jol_dir_sector)

    for ext in file_extents:
        padded_len = ext["sectors"] * SECTOR_SIZE
        out.extend(ext["data"])
        out.extend(b"\x00" * (padded_len - ext["size"]))

    return bytes(out)


def extract_agent_token(raw_input: str) -> str:
    """Accept raw token, full SIPGN install URL, or full pasted wget/curl command and extract token safely."""
    text = (raw_input or "").strip()
    if not text:
        return ""
    m = re.search(r"/api/v1/install/([A-Za-z0-9._-]+)", text)
    if m:
        return m.group(1)
    if re.match(r"^[A-Za-z0-9._-]+$", text):
        return text
    raise ValueError("Format token/perintah agen BGN tidak valid. Paste perintah lengkap dari portal SIPGN atau token alfanumerik.")


def validate_vm_inputs(
    sppg_id: str,
    email: str = "",
    agent_token: str = "",
    vm_user: str = "bgnadmin",
    vm_pass: str = "ChangeMe123!",
) -> dict[str, str]:
    """Validate and sanitize VM provisioning parameters against shell/YAML injection."""
    clean_sppg = re.sub(r"[^A-Za-z0-9_-]", "", sppg_id.strip().upper())
    if not clean_sppg or len(clean_sppg) < 3:
        raise ValueError("ID SPPG minimal 3 karakter alfanumerik (mis. DEMO0002).")

    clean_email = email.strip()
    if clean_email and not re.match(r"^[^@\s;\"'`$|&<>]+@[^@\s;\"'`$|&<>]+\.[^@\s;\"'`$|&<>]+$", clean_email):
        raise ValueError("Format email Kepala SPPG tidak valid atau mengandung karakter terlarang.")

    clean_tok = extract_agent_token(agent_token)

    clean_user = vm_user.strip()
    if not re.match(r"^[a-z][a-z0-9_-]{1,30}$", clean_user):
        raise ValueError("Username VM harus huruf kecil alfanumerik (2-31 karakter).")

    if not vm_pass or any(ch in vm_pass for ch in ("\n", "\r", "\x00")):
        raise ValueError("Password VM tidak valid.")

    hostname = re.sub(r"[^a-z0-9-]", "-", clean_sppg.lower()).strip("-") or "bgn-gateway"
    return {
        "sppg_id": clean_sppg,
        "hostname": hostname,
        "email": clean_email,
        "agent_token": clean_tok,
        "vm_user": clean_user,
        "vm_pass": vm_pass,
    }


def generate_vm_mac(sppg_id: str) -> dict[str, str]:
    """Generate deterministic locally-administered unicast MAC (02:42:47:xx:xx:xx) for ARP IP lookup."""
    digest = hashlib.sha256(sppg_id.strip().upper().encode("utf-8")).digest()
    octets = [0x02, 0x42, 0x47, digest[0], digest[1], digest[2]]
    mac_vbox = "".join(f"{b:02X}" for b in octets)
    mac_colon = ":".join(f"{b:02x}" for b in octets)
    mac_dash = "-".join(f"{b:02X}" for b in octets)
    return {"mac_vbox": mac_vbox, "mac_colon": mac_colon, "mac_dash": mac_dash}


def build_clean_suite_zip_bytes(suite_dir: Path | None = None) -> bytes:
    """Pack a clean portable bgn-nvr-suite zip (excluding .venv/.git/caches) for bundling inside seed.iso."""
    src = suite_dir or BASE_DIR
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(src.rglob("*")):
            rel = p.relative_to(src)
            if any(part in _SKIP_SUITE_DIRS for part in rel.parts) or p.suffix.lower() in _SKIP_SUITE_EXTS or p.is_symlink():
                continue
            if p.is_file():
                zf.write(p, Path("bgn-nvr-suite") / rel)
    return buf.getvalue()


def build_firstboot_script(
    sppg_id: str,
    kitchen_name: str,
    email: str,
    agent_token: str,
    vm_user: str,
    ka_sppg: str = "",
    owner_name: str = "",
    wizard_port: int = 8090,
    journald_max_mb: int = 200,
) -> str:
    """Build idempotent Linux first-boot script executed inside the Ubuntu 24.04 VM by cloud-init."""
    q_sppg = shlex.quote(sppg_id)
    q_kitchen = shlex.quote(kitchen_name or f"SPPG {sppg_id}")
    q_email = shlex.quote(email)
    q_ka = shlex.quote(ka_sppg)
    q_owner = shlex.quote(owner_name)
    q_tok = shlex.quote(agent_token)
    q_user = shlex.quote(vm_user)

    return f"""#!/usr/bin/env bash
set -euo pipefail

LOG="/var/log/bgn-firstboot.log"
exec > >(tee -a "$LOG") 2>&1
echo "=== [$(date -Iseconds)] BGN NVR VM First-Boot Provisioning Start ==="

SPPG_ID={q_sppg}
KITCHEN_NAME={q_kitchen}
KA_EMAIL={q_email}
KA_SPPG={q_ka}
OWNER_NAME={q_owner}
AGENT_TOKEN={q_tok}
VM_USER={q_user}
SUITE_DIR="/opt/bgn-nvr-suite"
STATUS_FILE="/var/lib/bgn-firstboot-status.json"

# 1. Harden journald, disable duplicate rsyslog, anti-kernel-panic sysctl & sleep targets for 24/7 operation
mkdir -p /etc/systemd/journald.conf.d
printf "[Journal]\\nSystemMaxUse={journald_max_mb}M\\nRuntimeMaxUse=32M\\nMaxRetentionSec=7day\\n" > /etc/systemd/journald.conf.d/size-limit.conf
systemctl restart systemd-journald || true
systemctl disable --now rsyslog.service syslog.socket >/dev/null 2>&1 || true
cat <<'SYSEOF' > /etc/sysctl.d/99-bgn-nvr.conf
kernel.panic = 10
kernel.panic_on_oops = 1
vm.panic_on_oom = 0
vm.swappiness = 20
SYSEOF
sysctl -p /etc/sysctl.d/99-bgn-nvr.conf >/dev/null 2>&1 || true
systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target || true

# 2. Auto-detect & format secondary unformatted VirtualBox data disk (/dev/sdb or /dev/vdb) -> /mnt/data
mkdir -p /mnt/data
ROOT_DISK=$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" 2>/dev/null | head -n 1 || true)
for dev in /dev/sdb /dev/vdb /dev/sdc; do
  [ -b "$dev" ] || continue
  base=$(basename "$dev")
  [ "$base" = "$ROOT_DISK" ] && continue
  fstype=$(blkid -o value -s TYPE "$dev" 2>/dev/null || true)
  if [ "$fstype" = "iso9660" ]; then
    continue
  fi
  if [ -z "$fstype" ]; then
    echo "Formatting dedicated NVR data disk $dev as ext4 (label bgn-data)..."
    mkfs.ext4 -F -L bgn-data "$dev"
    fstype="ext4"
  fi
  uuid=$(blkid -o value -s UUID "$dev" 2>/dev/null || true)
  if [ -n "$uuid" ]; then
    grep -q "$uuid" /etc/fstab || echo "UUID=$uuid /mnt/data $fstype defaults,nofail 0 2" >> /etc/fstab
    mountpoint -q /mnt/data || mount /mnt/data || true
    break
  fi
done
mkdir -p /mnt/data/rekaman_cctv
chown -R "$VM_USER:$VM_USER" /mnt/data

# 3. Extract bundled suite.zip from cidata ISO into /opt/bgn-nvr-suite
mkdir -p /mnt/cidata_seed
CIDATA_DEV=$(blkid -t LABEL=cidata -o device 2>/dev/null | head -n 1 || blkid -t LABEL=CIDATA -o device 2>/dev/null | head -n 1 || true)
if [ -n "$CIDATA_DEV" ]; then
  mount -o ro "$CIDATA_DEV" /mnt/cidata_seed || true
  if [ -f /mnt/cidata_seed/suite.zip ] && [ ! -f "$SUITE_DIR/wizard/app.py" ]; then
    echo "Extracting bgn-nvr-suite from cidata ISO..."
    mkdir -p /opt
    unzip -qo /mnt/cidata_seed/suite.zip -d /opt
  fi
  umount /mnt/cidata_seed || true
fi
rmdir /mnt/cidata_seed 2>/dev/null || true

# 4. Install Python virtualenv & start BGN Setup Wizard (:8090)
WIZARD_OK="false"
if [ -f "$SUITE_DIR/requirements.txt" ]; then
  mkdir -p "$SUITE_DIR/data"
  chown -R "$VM_USER:$VM_USER" "$SUITE_DIR"
  cd "$SUITE_DIR"
  if [ ! -d ".venv" ]; then
    sudo -u "$VM_USER" python3 -m venv .venv
  fi
  sudo -u "$VM_USER" .venv/bin/pip install --upgrade pip -q || true
  sudo -u "$VM_USER" .venv/bin/pip install --prefer-binary -r requirements.txt -q

  # Seed initial nvr_config.json if absent
  if [ ! -f "$SUITE_DIR/nvr_config.json" ]; then
    "$SUITE_DIR/.venv/bin/python3" -c '
import json, pathlib, sys
cfg = {{
    "sppg_id": sys.argv[1],
    "kitchen_name": sys.argv[2],
    "email": sys.argv[3],
    "ka_sppg": sys.argv[4],
    "owner_name": sys.argv[5],
    "record_dir": "/mnt/data/rekaman_cctv",
    "cameras": [],
}}
pathlib.Path(sys.argv[6]).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
' "$SPPG_ID" "$KITCHEN_NAME" "$KA_EMAIL" "$KA_SPPG" "$OWNER_NAME" "$SUITE_DIR/nvr_config.json"
    chown "$VM_USER:$VM_USER" "$SUITE_DIR/nvr_config.json"
  fi

  cat > /etc/systemd/system/bgn-wizard.service <<UNIT
[Unit]
Description=BGN NVR Suite Web Wizard (:8090)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
StartLimitBurst=0

[Service]
Type=simple
User=$VM_USER
WorkingDirectory=$SUITE_DIR
ExecStart=$SUITE_DIR/.venv/bin/python3 -m uvicorn wizard.app:app --host 0.0.0.0 --port {wizard_port}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now bgn-wizard.service
  WIZARD_OK="true"
fi

# 5. Auto-install BGN VPN (setup-linux via safe PTY) and optional SIPGN ONVIF Agent
BGN_VPN_OK="skipped"
if [ -n "$SPPG_ID" ] && [ -n "$KA_EMAIL" ] && [ -x "$SUITE_DIR/.venv/bin/python3" ]; then
  echo "Running automated BGN VPN & Agent enrollment via PTY..."
  if "$SUITE_DIR/.venv/bin/python3" -c '
import sys
sys.path.insert(0, "/opt/bgn-nvr-suite")
from wizard.app import build_bgn_install_plan, _execute_bgn_install_linux
plan = build_bgn_install_plan(sys.argv[1], sys.argv[2], sys.argv[3])
ok, out = _execute_bgn_install_linux(plan)
print(out)
sys.exit(0 if ok else 1)
' "$SPPG_ID" "$KA_EMAIL" "$AGENT_TOKEN"; then
    BGN_VPN_OK="ok"
  else
    BGN_VPN_OK="failed_check_log"
  fi
fi

# 5b. Re-apply non-root ownership after root Step 5 (prevents SQLite data/bgn_suite.db readonly 500 error)
if [ -d "$SUITE_DIR" ]; then
  chown -R "$VM_USER:$VM_USER" "$SUITE_DIR"
  if [ "$WIZARD_OK" = "true" ]; then
    systemctl restart bgn-wizard.service || true
  fi
fi

printf '{{"sppg_id":"%s","wizard_ok":%s,"bgn_vpn":"%s","finished_at":"%s"}}\\n' \
  "$SPPG_ID" "$WIZARD_OK" "$BGN_VPN_OK" "$(date -Iseconds)" > "$STATUS_FILE"
echo "=== [$(date -Iseconds)] BGN NVR VM First-Boot Completed (wizard=$WIZARD_OK, bgn=$BGN_VPN_OK) ==="
"""


def build_cloud_init_meta_data(sppg_id: str, hostname: str) -> str:
    inst_id = f"bgn-{hostname}-{hashlib.sha256(sppg_id.encode()).hexdigest()[:8]}"
    return f"instance-id: {inst_id}\nlocal-hostname: {hostname}\n"


def build_cloud_init_user_data(
    sppg_id: str,
    kitchen_name: str,
    email: str = "",
    agent_token: str = "",
    vm_user: str = "bgnadmin",
    vm_pass: str = "ChangeMe123!",
    ka_sppg: str = "",
    owner_name: str = "",
    policy_path: Path | None = None,
) -> str:
    """Build valid `#cloud-config` YAML for unattended Ubuntu 24.04 Server provisioning."""
    policy = load_policy(policy_path)
    jmax = int(policy.get("nvr_defaults", {}).get("journald_max_mb", 200))
    wport = int(policy.get("windows_vm", {}).get("wizard_port", 8090))

    vals = validate_vm_inputs(sppg_id, email, agent_token, vm_user, vm_pass)
    firstboot_sh = build_firstboot_script(
        sppg_id=vals["sppg_id"],
        kitchen_name=kitchen_name or f"SPPG {vals['sppg_id']}",
        email=vals["email"],
        agent_token=vals["agent_token"],
        vm_user=vals["vm_user"],
        ka_sppg=ka_sppg.strip(),
        owner_name=owner_name.strip(),
        wizard_port=wport,
        journald_max_mb=jmax,
    )
    b64_script = base64.b64encode(firstboot_sh.encode("utf-8")).decode("ascii")
    # Safe YAML double-quoted scalar for password
    esc_pass = vals["vm_pass"].replace("\\", "\\\\").replace('"', '\\"')

    lines = [
        "#cloud-config",
        f"hostname: {vals['hostname']}",
        "manage_etc_hosts: true",
        "timezone: Asia/Makassar",
        "ssh_pwauth: true",
        "users:",
        f"  - name: {vals['vm_user']}",
        "    groups: [sudo, adm, video]",
        "    shell: /bin/bash",
        "    lock_passwd: false",
        "    sudo: ALL=(ALL) NOPASSWD:ALL",
        "chpasswd:",
        "  expire: false",
        "  users:",
        f'    - name: {vals["vm_user"]}',
        f'      password: "{esc_pass}"',
        "      type: text",
        "package_update: true",
        "package_upgrade: false",
        "packages:",
        "  - python3-venv",
        "  - python3-pip",
        "  - ffmpeg",
        "  - curl",
        "  - wget",
        "  - parted",
        "  - unzip",
        "  - avahi-daemon",
        "write_files:",
        "  - path: /usr/local/bin/bgn-firstboot.sh",
        "    permissions: '0755'",
        "    owner: root:root",
        "    encoding: b64",
        f"    content: {b64_script}",
        "runcmd:",
        "  - [systemctl, enable, --now, avahi-daemon]",
        "  - [/usr/local/bin/bgn-firstboot.sh]",
        "",
    ]
    return "\n".join(lines)


def create_nocloud_seed_iso(
    out_path: Path,
    sppg_id: str,
    kitchen_name: str = "",
    email: str = "",
    agent_token: str = "",
    vm_user: str | None = None,
    vm_pass: str | None = None,
    ka_sppg: str = "",
    owner_name: str = "",
    include_suite_dir: Path | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Generate a ready-to-boot VirtualBox NoCloud `seed.iso` (volume ID `cidata`)."""
    policy = load_policy(policy_path)
    vm_cfg = policy.get("windows_vm", {})
    user = vm_user or str(vm_cfg.get("vm_user", "bgnadmin"))
    pwd = vm_pass or str(vm_cfg.get("vm_default_pass", "ChangeMe123!"))

    vals = validate_vm_inputs(sppg_id, email, agent_token, user, pwd)
    mac_info = generate_vm_mac(vals["sppg_id"])
    meta_data = build_cloud_init_meta_data(vals["sppg_id"], vals["hostname"])
    user_data = build_cloud_init_user_data(
        sppg_id=vals["sppg_id"],
        kitchen_name=kitchen_name or f"SPPG {vals['sppg_id']}",
        email=vals["email"],
        agent_token=vals["agent_token"],
        vm_user=vals["vm_user"],
        vm_pass=vals["vm_pass"],
        ka_sppg=ka_sppg,
        owner_name=owner_name,
        policy_path=policy_path,
    )

    iso_files: dict[str, bytes] = {
        "meta-data": meta_data.encode("utf-8"),
        "user-data": user_data.encode("utf-8"),
    }
    suite_bundled = False
    if include_suite_dir is not None and include_suite_dir.is_dir():
        iso_files["suite.zip"] = build_clean_suite_zip_bytes(include_suite_dir)
        suite_bundled = True

    iso_bytes = build_iso9660_joliet_bytes(iso_files, volume_id="cidata")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(iso_bytes)

    return {
        "ok": True,
        "iso_path": str(out_path.resolve()),
        "iso_bytes": len(iso_bytes),
        "sha256": hashlib.sha256(iso_bytes).hexdigest(),
        "volume_id": "cidata",
        "files": sorted(iso_files.keys()),
        "suite_bundled": suite_bundled,
        "sppg_id": vals["sppg_id"],
        "hostname": vals["hostname"],
        "mdns_host": f"{vals['hostname']}.local",
        "vm_user": vals["vm_user"],
        **mac_info,
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate VirtualBox NoCloud seed.iso (cidata) for BGN NVR VM")
    parser.add_argument("--sppg", required=True, help="SPPG ID (e.g., DEMO0002)")
    parser.add_argument("--kitchen-name", default="", help="Human-readable kitchen name")
    parser.add_argument("--email", default="", help="Email Kepala SPPG for BGN VPN enrollment")
    parser.add_argument("--ka-sppg", default="", help="Nama Kepala SPPG (opsional)")
    parser.add_argument("--owner-name", default="", help="Nama Pemilik / Mitra Yayasan (opsional)")
    parser.add_argument("--agent-token", default="", help="Optional SIPGN ONVIF Agent install token")
    parser.add_argument("--vm-user", default="", help="Linux VM username (default from policy_state.json)")
    parser.add_argument("--vm-pass", default="", help="Linux VM password (default from policy_state.json)")
    parser.add_argument("--include-suite-dir", default="", help="Path to bgn-nvr-suite folder to bundle as suite.zip")
    parser.add_argument("--out", required=True, help="Output path for seed.iso")
    args = parser.parse_args(argv)

    suite_dir = Path(args.include_suite_dir) if args.include_suite_dir else None
    result = create_nocloud_seed_iso(
        out_path=Path(args.out),
        sppg_id=args.sppg,
        kitchen_name=args.kitchen_name,
        email=args.email,
        agent_token=args.agent_token,
        vm_user=args.vm_user or None,
        vm_pass=args.vm_pass or None,
        ka_sppg=args.ka_sppg,
        owner_name=args.owner_name,
        include_suite_dir=suite_dir,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
