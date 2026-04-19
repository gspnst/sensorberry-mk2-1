#!/usr/bin/env bash
# =============================================================================
# install.sh — Proximity Monitor Mk2.1
# Full installer for Raspberry Pi 3B+ (Raspberry Pi OS Bookworm / Bullseye)
#
# Usage:
#   sudo bash install.sh
#
# Safe to re-run — idempotent. Does not touch the database or saved logs.
# =============================================================================
set -euo pipefail

INSTALL_DIR="/opt/proximity-monitor"
SERVICE_NAME="proximity-monitor"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
DBUS_POLICY="/etc/dbus-1/system.d/proximity-monitor.conf"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Colour helpers
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
ok()   { echo -e "${GREEN}  ✓ $*${NC}"; }
warn() { echo -e "${YELLOW}  ⚠ $*${NC}"; }
fail() { echo -e "${RED}  ✗ $*${NC}"; exit 1; }
step() { echo -e "\n${YELLOW}[$1]${NC} $2"; }

# Must run as root
if [[ $EUID -ne 0 ]]; then
    fail "Please run as root: sudo bash install.sh"
fi

echo ""
echo "  ╔══════════════════════════════════════╗"
echo "  ║   PROXIMITY MONITOR Mk2.1            ║"
echo "  ║   Installer for Raspberry Pi 3B+     ║"
echo "  ╚══════════════════════════════════════╝"
echo ""

# ── Step 1: System packages ───────────────────────────────────────────────────
step "1/8" "Installing system packages…"
apt-get update -qq
apt-get install -y -qq \
    python3 python3-pip python3-venv \
    bluez bluez-tools \
    libglib2.0-dev \
    dbus \
    net-tools wget curl
ok "System packages installed"

# ── Step 2: Bluetooth setup ───────────────────────────────────────────────────
step "2/8" "Configuring Bluetooth…"

systemctl enable bluetooth 2>/dev/null
systemctl start bluetooth  2>/dev/null || true

# Unblock RF-kill (soft block)
rfkill unblock bluetooth 2>/dev/null || true
rfkill unblock all       2>/dev/null || true

# Bring adapter up
hciconfig hci0 up 2>/dev/null || warn "Could not bring hci0 up now — service will retry on start"

# AutoEnable on boot
BT_CONF="/etc/bluetooth/main.conf"
if grep -q "^#AutoEnable=false" "${BT_CONF}" 2>/dev/null; then
    sed -i 's/^#AutoEnable=false/AutoEnable=true/' "${BT_CONF}"
elif grep -q "^AutoEnable=" "${BT_CONF}" 2>/dev/null; then
    sed -i 's/^AutoEnable=.*/AutoEnable=true/' "${BT_CONF}"
else
    echo -e "\n[Policy]\nAutoEnable=true" >> "${BT_CONF}"
fi

# Persist RF-kill unblock via udev
cat > /etc/udev/rules.d/90-rfkill-bt.rules << 'EOF'
ACTION=="add", SUBSYSTEM=="rfkill", ATTR{type}=="bluetooth", ATTR{state}="1"
EOF
ok "Bluetooth configured (AutoEnable=true, RF-kill unblocked)"

# ── Step 3: D-Bus policy ──────────────────────────────────────────────────────
step "3/8" "Installing D-Bus policy for BlueZ access…"
cat > "${DBUS_POLICY}" << 'EOF'
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
  "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root">
    <allow own="org.bluez"/>
    <allow send_destination="org.bluez"/>
    <allow send_interface="org.bluez.Adapter1"/>
    <allow send_interface="org.bluez.Device1"/>
    <allow send_interface="org.freedesktop.DBus.ObjectManager"/>
    <allow send_interface="org.freedesktop.DBus.Properties"/>
  </policy>
</busconfig>
EOF
systemctl reload dbus 2>/dev/null || true
ok "D-Bus policy installed"

# ── Step 4: Application files ─────────────────────────────────────────────────
step "4/8" "Installing application files to ${INSTALL_DIR}…"
mkdir -p "${INSTALL_DIR}/templates" "${INSTALL_DIR}/logs"

cp "${SCRIPT_DIR}/app.py"                       "${INSTALL_DIR}/app.py"
cp "${SCRIPT_DIR}/scanner.py"                   "${INSTALL_DIR}/scanner.py"
cp "${SCRIPT_DIR}/oui.py"                       "${INSTALL_DIR}/oui.py"
cp "${SCRIPT_DIR}/requirements.txt"             "${INSTALL_DIR}/requirements.txt"
cp "${SCRIPT_DIR}/templates/index.html"         "${INSTALL_DIR}/templates/index.html"
ok "Application files copied"

# ── Step 5: OUI database ──────────────────────────────────────────────────────
step "5/8" "Downloading IEEE OUI database (~7 MB)…"
OUI_DEST="${INSTALL_DIR}/oui.csv"
if wget -q --timeout=30 --tries=3 \
       -O "${OUI_DEST}" \
       "https://standards-oui.ieee.org/oui/oui.csv"; then
    LINES=$(wc -l < "${OUI_DEST}")
    ok "OUI database downloaded (${LINES} lines)"
else
    warn "OUI download failed — manufacturer lookup will show 'Unknown'."
    warn "Retry manually: wget -O ${OUI_DEST} https://standards-oui.ieee.org/oui/oui.csv"
fi

# ── Step 6: Python virtualenv ─────────────────────────────────────────────────
step "6/8" "Setting up Python virtual environment…"
python3 -m venv "${INSTALL_DIR}/venv"
"${INSTALL_DIR}/venv/bin/pip" install --quiet --upgrade pip
"${INSTALL_DIR}/venv/bin/pip" install --quiet -r "${INSTALL_DIR}/requirements.txt"
ok "Python environment ready"

# ── Step 7: systemd service ───────────────────────────────────────────────────
step "7/8" "Installing systemd service…"
cat > "${SERVICE_FILE}" << EOF
[Unit]
Description=Proximity Monitor Mk2.1
Documentation=https://github.com/your-username/proximity-monitor
After=network.target bluetooth.target
Wants=bluetooth.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
ExecStartPre=/usr/bin/hciconfig hci0 up
ExecStart=${INSTALL_DIR}/venv/bin/python app.py
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
AmbientCapabilities=CAP_NET_RAW CAP_NET_ADMIN
CapabilityBoundingSet=CAP_NET_RAW CAP_NET_ADMIN

[Install]
WantedBy=multi-user.target
EOF
ok "Service file written"

# ── Step 8: Enable and start ──────────────────────────────────────────────────
step "8/8" "Enabling and starting service…"
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}"
systemctl restart "${SERVICE_NAME}"

# Wait a moment and check
sleep 3
if systemctl is-active --quiet "${SERVICE_NAME}"; then
    ok "Service is running"
else
    warn "Service did not start cleanly — check logs:"
    warn "  sudo journalctl -u ${SERVICE_NAME} -n 40 --no-pager"
fi

# ── Summary ───────────────────────────────────────────────────────────────────
PI_IP=$(hostname -I | awk '{print $1}')
echo ""
echo "  ╔══════════════════════════════════════╗"
echo "  ║   INSTALLATION COMPLETE              ║"
echo "  ╚══════════════════════════════════════╝"
echo ""
echo "  Dashboard:  http://${PI_IP}:5000"
echo ""
echo "  Remote access (no port forwarding):"
echo "    curl -fsSL https://tailscale.com/install.sh | sh"
echo "    sudo tailscale up"
echo ""
echo "  Service commands:"
echo "    sudo systemctl status ${SERVICE_NAME}"
echo "    sudo journalctl -u ${SERVICE_NAME} -f"
echo "    sudo systemctl restart ${SERVICE_NAME}"
echo ""
