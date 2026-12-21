#!/usr/bin/env bash
# Permanent Anti-OOM Deadlock, Anti-Kernel-Panic & Anti-Syslog-Bloat Hardening
# Idempotent and zero-downtime (does NOT restart mediamtx/nvr-web).
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Harus dijalankan sebagai root/sudo: sudo bash $0" >&2
  exit 1
fi

echo "=== BGN NVR Anti-OOM & Log Hardening ==="

# 1. Cap systemd-journald & eliminate rsyslog 50 GB bloat
mkdir -p /etc/systemd/journald.conf.d
cat <<'EOF' > /etc/systemd/journald.conf.d/size-limit.conf
[Journal]
SystemMaxUse=100M
RuntimeMaxUse=32M
MaxRetentionSec=7day
EOF
systemctl restart systemd-journald || true
journalctl --vacuum-size=100M >/dev/null 2>&1 || true

# Disable duplicate rsyslog (Ubuntu 24.04 already captures logs in journald)
systemctl disable --now rsyslog.service syslog.socket >/dev/null 2>&1 || true

# Clean existing bloated syslog / kern.log files (> 10 MB)
for f in /var/log/syslog /var/log/kern.log; do
  if [ -f "$f" ]; then
    fsize=$(stat -c%s "$f" 2>/dev/null || echo 0)
    if [ "$fsize" -gt 10485760 ]; then
      truncate -s 0 "$f" || true
    fi
  fi
done
for f in /var/log/syslog.* /var/log/kern.log.*; do
  [ -f "$f" ] || continue
  fsize=$(stat -c%s "$f" 2>/dev/null || echo 0)
  if [ "$fsize" -gt 10485760 ]; then
    rm -f "$f" || true
  fi
done

# Belt-and-suspenders logrotate cap
cat <<'EOF' > /etc/logrotate.d/bgn-syslog-cap
/var/log/syslog
/var/log/kern.log
{
    rotate 2
    daily
    maxsize 50M
    missingok
    notifempty
    compress
    delaycompress
    copytruncate
}
EOF

# 2. Anti-Kernel-Panic Auto-Reboot & OOM safety (sysctl)
cat <<'EOF' > /etc/sysctl.d/99-bgn-nvr.conf
kernel.panic = 10
kernel.panic_on_oops = 1
vm.panic_on_oom = 0
vm.swappiness = 20
EOF
sysctl -p /etc/sysctl.d/99-bgn-nvr.conf >/dev/null 2>&1 || true

# 3. Ensure >= 2 GB Swap (Anti-OOM Deadlock; zero-disk zram fallback for tight root /)
SWAP_MB=$(free -m | awk '/^Swap:/{print $2}')
ROOT_FREE_MB=$(df -m / | awk 'NR==2{print $4}')
if [ "${SWAP_MB:-0}" -lt 1800 ] && [ "${ROOT_FREE_MB:-0}" -gt 4096 ] && [ ! -f /swapfile_bgn ]; then
  echo "Membuat swapfile 2 GB (/swapfile_bgn)..."
  (fallocate -l 2G /swapfile_bgn || dd if=/dev/zero of=/swapfile_bgn bs=1M count=2048 status=none)
  chmod 600 /swapfile_bgn
  mkswap /swapfile_bgn >/dev/null
  swapon /swapfile_bgn
  grep -q '^/swapfile_bgn ' /etc/fstab || echo '/swapfile_bgn none swap sw 0 0' >> /etc/fstab
elif [ "${SWAP_MB:-0}" -lt 1800 ] && modinfo zram >/dev/null 2>&1; then
  echo "Root disk lega terbatas (${ROOT_FREE_MB:-0} MB) — mengaktifkan zram swap 2 GB (0 MB disk)..."
  cat <<'ZEOF' > /usr/local/sbin/bgn-zram-swap.sh
#!/usr/bin/env bash
set -euo pipefail
if swapon --show=NAME --noheadings 2>/dev/null | grep -q '/dev/zram'; then
  exit 0
fi
modprobe zram
if command -v zramctl >/dev/null 2>&1; then
  DEV=$(zramctl --find --size 2G -a zstd 2>/dev/null || zramctl --find --size 2G)
else
  DEV="/dev/zram0"
  echo 2147483648 > /sys/block/zram0/disksize
fi
mkswap "$DEV" >/dev/null
swapon -p 100 "$DEV"
ZEOF
  chmod +x /usr/local/sbin/bgn-zram-swap.sh
  cat <<'ZEOF' > /etc/systemd/system/bgn-zram-swap.service
[Unit]
Description=BGN NVR Compressed ZRAM Swap (2GB, zero disk)
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/bgn-zram-swap.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
ZEOF
  systemctl daemon-reload
  systemctl enable --now bgn-zram-swap.service
fi

# 4. Zero-downtime systemd MemoryHigh / MemoryMax guards
TOTAL_MB=$(free -m | awk '/^Mem:/{print $2}')
if [ "${TOTAL_MB:-0}" -le 2048 ]; then
  NVR_HIGH="380M"
  NVR_MAX="550M"
  MTX_HIGH="650M"
  MTX_MAX="900M"
else
  NVR_HIGH="600M"
  NVR_MAX="950M"
  MTX_HIGH="1200M"
  MTX_MAX="1800M"
fi

if systemctl list-unit-files nvr-web.service --no-legend 2>/dev/null | grep -q '^nvr-web\.service'; then
  mkdir -p /etc/systemd/system/nvr-web.service.d
  cat <<EOF > /etc/systemd/system/nvr-web.service.d/memory-guard.conf
[Service]
MemoryHigh=${NVR_HIGH}
MemoryMax=${NVR_MAX}
OOMPolicy=kill
Restart=always
RestartSec=3
EOF
fi

if systemctl list-unit-files mediamtx.service --no-legend 2>/dev/null | grep -q '^mediamtx\.service'; then
  mkdir -p /etc/systemd/system/mediamtx.service.d
  cat <<EOF > /etc/systemd/system/mediamtx.service.d/memory-guard.conf
[Service]
MemoryHigh=${MTX_HIGH}
MemoryMax=${MTX_MAX}
OOMPolicy=kill
Restart=always
RestartSec=3
EOF
fi

systemctl daemon-reload
if systemctl list-unit-files nvr-web.service --no-legend 2>/dev/null | grep -q '^nvr-web\.service'; then
  systemctl set-property nvr-web.service MemoryHigh="${NVR_HIGH}" MemoryMax="${NVR_MAX}" 2>/dev/null || true
fi
if systemctl list-unit-files mediamtx.service --no-legend 2>/dev/null | grep -q '^mediamtx\.service'; then
  systemctl set-property mediamtx.service MemoryHigh="${MTX_HIGH}" MemoryMax="${MTX_MAX}" 2>/dev/null || true
fi

PANIC_VAL=$(sysctl -n kernel.panic 2>/dev/null || echo "?")
SWAP_NOW=$(free -m | awk '/^Swap:/{print $2}')
JOURNAL_NOW=$(journalctl --disk-usage 2>/dev/null | grep -oE '[0-9.]+[KMGT]' | head -n 1 || echo "?")
NVR_ST=$(systemctl is-active nvr-web.service 2>/dev/null || echo "missing")
MTX_ST=$(systemctl is-active mediamtx.service 2>/dev/null || echo "missing")
echo "PANIC=${PANIC_VAL} SWAP_MB=${SWAP_NOW} JOURNAL=${JOURNAL_NOW} NVR=${NVR_ST} MTX=${MTX_ST}"
