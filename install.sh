#!/usr/bin/env bash
# Installs the Starlink Monitor as a systemd service (Raspberry Pi OS / Debian / Ubuntu).
# Run from this folder:  sudo ./install.sh
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="${SUDO_USER:-$(whoami)}"
echo "[*] Installing system packages..."
apt-get update -qq && apt-get install -y -qq python3 python3-venv python3-pip >/dev/null
echo "[*] Creating virtualenv..."
sudo -u "$USER_NAME" python3 -m venv "$DIR/.venv"
sudo -u "$USER_NAME" "$DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u "$USER_NAME" "$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"
[ -f "$DIR/config.json" ] || sudo -u "$USER_NAME" cp "$DIR/config.example.json" "$DIR/config.json"
echo "[*] Installing systemd service..."
sed -e "s#__DIR__#$DIR#g" -e "s#__USER__#$USER_NAME#g" "$DIR/starlink-monitor.service" > /etc/systemd/system/starlink-monitor.service
systemctl daemon-reload
systemctl enable --now starlink-monitor
IP="$(hostname -I | awk '{print $1}')"
echo
echo "[✔] Running:  http://$IP:8088"
echo "    Logs:     journalctl -u starlink-monitor -f"
echo "    Diagnose: $DIR/.venv/bin/python $DIR/app.py --check"
echo "    Edit $DIR/config.json then: sudo systemctl restart starlink-monitor"
