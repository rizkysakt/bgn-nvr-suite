#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "=== BGN NVR Suite — 1-Click Installer (Ubuntu 24/7 Kiosk Ready) ==="

# 1. Auto-fix cdrom repo if present
sudo sed -i '/cdrom/s/^/# /' /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true

# 2. Install base dependencies (including parted for smart storage inspection)
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg curl wget openssh-server parted

# 3. Harden 24/7 Server & Kiosk Anti-Lock / Anti-Sleep + Cap journald to 200 MB
echo "Mengonfigurasi Anti-Sleep 24/7, Anti-Lock layar, & batas log journald (200 MB)..."
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target || true
sudo mkdir -p /etc/systemd/journald.conf.d
printf "[Journal]\nSystemMaxUse=200M\nRuntimeMaxUse=64M\n" | sudo tee /etc/systemd/journald.conf.d/size-limit.conf >/dev/null
sudo systemctl restart systemd-journald || true

if command -v gsettings >/dev/null 2>&1; then
  gsettings set org.gnome.desktop.session idle-delay 0 2>/dev/null || true
  gsettings set org.gnome.desktop.screensaver lock-enabled false 2>/dev/null || true
  gsettings set org.gnome.desktop.screensaver idle-activation-enabled false 2>/dev/null || true
  gsettings set org.gnome.settings-daemon.plugins.power idle-dim false 2>/dev/null || true
  gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing' 2>/dev/null || true
fi
if command -v xset >/dev/null 2>&1 && [ -n "${DISPLAY:-}" ]; then
  xset s off -dpms s noblank 2>/dev/null || true
fi

# 4. Setup Python venv
cd "$APP_DIR"
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# 5. Launch Web Wizard (:8090)
echo "Membuka Web Wizard di http://localhost:8090 ..."
(sleep 2 && xdg-open http://localhost:8090 >/dev/null 2>&1 || true) &
python3 -m uvicorn wizard.app:app --host 0.0.0.0 --port 8090
