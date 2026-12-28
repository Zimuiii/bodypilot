#!/usr/bin/env bash
set -euo pipefail

# Ubuntu 24.04 LTS Provisioning Script for BodyPilot on ASUS FX502VM
# Hardware: Intel i7-7700HQ (45W) + NVIDIA GTX 1060 (Pascal, Optimus) + 16GB RAM + 1TB SSD
# Target idle draw: 10W-14W (~7.2-10.1 kWh/month)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APP_ROOT="${APP_ROOT:-/srv/bodypilot}"
TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(eval echo "~${TARGET_USER}")"

echo "==> [1/7] Checking GPU hardware (ASUS FX502VM Pascal GTX 1060 guardrail)"
lspci | grep -iE "vga|3d" || true
echo "NOTE: GTX 1060 is Pascal architecture. NEVER install Ubuntu's '-open' NVIDIA kernel driver."

echo "==> [2/7] Installing system packages, Node.js 22+, uv, gnome-keyring, and on-demand WebVNC"
sudo apt-get update
sudo apt-get install -y \
  curl git jq sqlite3 ca-certificates gnupg \
  dbus-x11 gnome-keyring libsecret-tools \
  linux-tools-common cpufrequtils \
  tigervnc-standalone-server novnc websockify openbox

if ! command -v node >/dev/null 2>&1 || [ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 22 ]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi

if ! sudo -u "${TARGET_USER}" bash -lc 'command -v uv >/dev/null 2>&1'; then
  sudo -u "${TARGET_USER}" bash -lc 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi

echo "==> [3/7] Installing Antigravity CLI (agy)"
if ! sudo -u "${TARGET_USER}" bash -lc 'command -v agy >/dev/null 2>&1'; then
  sudo -u "${TARGET_USER}" bash -lc 'curl -fsSL https://antigravity.google/cli/install.sh | bash'
fi

echo "==> [4/7] Applying FX502VM 7x24 low-power tuning"
# Optimus Intel-only mode + PCI Runtime PM to keep Pascal GTX 1060 powered down (0W idle)
if command -v prime-select >/dev/null 2>&1; then
  sudo prime-select intel || true
fi

cat <<'EOF' | sudo tee /etc/udev/rules.d/80-nvidia-pm.rules >/dev/null
# Keep NVIDIA GTX 1060 (Pascal) PCI functions in Runtime PM auto-suspend when idle
ACTION=="add", SUBSYSTEM=="pci", ATTR{vendor}=="0x10de", ATTR{class}=="0x03[0-9]*", ATTR{power/control}="auto"
ACTION=="add", SUBSYSTEM=="pci", ATTR{vendor}=="0x10de", ATTR{class}=="0x040300", ATTR{power/control}="auto"
EOF
sudo udevadm control --reload-rules || true

# Lid-close keep-alive via drop-in config (idempotent even when base file lacks keys)
sudo mkdir -p /etc/systemd/logind.conf.d
cat <<'EOF' | sudo tee /etc/systemd/logind.conf.d/99-lid-ignore.conf >/dev/null
[Login]
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
EOF
sudo systemctl restart systemd-logind || true

# Console backlight auto-blank after 60s
if ! grep -q "consoleblank=60" /etc/default/grub; then
  sudo sed -i 's/GRUB_CMDLINE_LINUX_DEFAULT="\([^"]*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 consoleblank=60"/' /etc/default/grub
  sudo update-grub || true
fi

# CPU powersave governor
echo 'GOVERNOR="powersave"' | sudo tee /etc/default/cpufrequtils >/dev/null
sudo systemctl restart cpufrequtils || true

# Disable Wi-Fi powersave (prevents DingTalk Stream WebSocket overnight drops if not using RJ45)
sudo mkdir -p /etc/NetworkManager/conf.d
cat <<'EOF' | sudo tee /etc/NetworkManager/conf.d/99-disable-wifi-powersave.conf >/dev/null
[connection]
wifi.powersave = 2
EOF
sudo systemctl reload NetworkManager 2>/dev/null || true

# Persistent ASUS battery charge limit (60%) via asus-nb-wmi if exposed by BIOS
if [ -w /sys/class/power_supply/BAT0/charge_control_end_threshold ]; then
  echo 60 | sudo tee /sys/class/power_supply/BAT0/charge_control_end_threshold >/dev/null
  cat <<'EOF' | sudo tee /etc/systemd/system/asus-battery-limit.service >/dev/null
[Unit]
Description=Set ASUS battery charge limit to 60 percent
After=multi-user.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'echo 60 > /sys/class/power_supply/BAT0/charge_control_end_threshold'

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable asus-battery-limit.service || true
  echo "Set persistent ASUS battery charge_control_end_threshold=60%"
else
  echo "WARN: Old FX502VM BIOS may not expose charge_control_end_threshold; inspect internal battery periodically or disconnect if aged."
fi

echo "==> [5/7] Setting up ${APP_ROOT} directory, permissions, and Python venv"
if [ ! -f "${APP_ROOT}/pyproject.toml" ]; then
  echo "Syncing repository from ${REPO_ROOT} -> ${APP_ROOT}..."
  sudo mkdir -p "${APP_ROOT}"
  sudo cp -a "${REPO_ROOT}/." "${APP_ROOT}/"
fi
sudo mkdir -p "${APP_ROOT}/users/me/zepp-data" "${APP_ROOT}/users/me/memory" "${APP_ROOT}/users/me/reports" "${APP_ROOT}/users/me/uploads" "${APP_ROOT}/state"
sudo chown -R "${TARGET_USER}:${TARGET_USER}" "${APP_ROOT}"
chmod 700 "${APP_ROOT}/users/me/zepp-data"

sudo -u "${TARGET_USER}" bash -lc "cd '${APP_ROOT}' && uv sync"

echo "==> [6/7] Enabling unattended systemd --user linger, VNC xstartup, and service units"
sudo loginctl enable-linger "${TARGET_USER}"
sudo -u "${TARGET_USER}" mkdir -p "${TARGET_HOME}/.config/systemd/user" "${TARGET_HOME}/.vnc"
if [ ! -f "${TARGET_HOME}/.vnc/xstartup" ]; then
  sudo -u "${TARGET_USER}" tee "${TARGET_HOME}/.vnc/xstartup" >/dev/null <<'EOF'
#!/bin/sh
unset SESSION_MANAGER
unset DBUS_SESSION_BUS_ADDRESS
exec openbox-session
EOF
  sudo -u "${TARGET_USER}" chmod +x "${TARGET_HOME}/.vnc/xstartup"
fi
sudo -u "${TARGET_USER}" cp "${APP_ROOT}/deploy/bodypilot.service" "${TARGET_HOME}/.config/systemd/user/bodypilot.service"
sudo -u "${TARGET_USER}" cp "${APP_ROOT}/deploy/bodypilot-vnc.service" "${TARGET_HOME}/.config/systemd/user/bodypilot-vnc.service"

echo "==> [7/7] Manual one-time initialization checklist:"
cat <<EOF
1. Install ZeppBridge v3.4.1+ (desktop + zeppbridge-cli + zeppbridge-mcp) from:
   https://github.com/lingcang728/ZeppBridge/releases
2. Set a one-time VNC password ('vncpasswd'), start on-demand WebVNC, and log in to ZeppBridge ONCE:
   systemctl --user start bodypilot-vnc.service
   # From your Mac/PC via SSH port-forward (websockify listens strictly on 127.0.0.1:6080):
   #   ssh -L 6080:127.0.0.1:6080 ${TARGET_USER}@<server-ip>
   # Open http://127.0.0.1:6080/vnc.html and run:
   ZEPPBRIDGE_CREDENTIAL_STORE=file ZEPPBRIDGE_DATA_DIR=${APP_ROOT}/users/me/zepp-data zeppbridge
   - Connect Official + Advanced channels, enable 'Allow AI to publish training plans' (aiMayPublish).
   - Verify permissions: chmod 600 ${APP_ROOT}/users/me/zepp-data/credentials.json
   - Stop WebVNC when finished: systemctl --user stop bodypilot-vnc.service
3. Initialize headless heart-rate zones once:
   ZEPPBRIDGE_CREDENTIAL_STORE=file ZEPPBRIDGE_DATA_DIR=${APP_ROOT}/users/me/zepp-data \\
     zeppbridge-cli zones --set hr_reserve --max-basis observed_max --resting-basis device_resting
4. Sign in to Antigravity CLI with your Google account membership (agy supports file-backed 0600 OAuth token for headless restarts):
   agy login --no-browser && agy login --status
5. Copy MCP & agy settings templates and restrict permissions to 0600:
   mkdir -p ~/.gemini/config ~/.gemini/antigravity-cli
   cp ${APP_ROOT}/deploy/mcp_config.example.json ~/.gemini/config/mcp_config.json
   cp ${APP_ROOT}/deploy/agy_settings.example.json ~/.gemini/antigravity-cli/settings.json
   chmod 600 ~/.gemini/config/mcp_config.json
6. Fill in ${APP_ROOT}/.env and ${APP_ROOT}/users/me/profile.yaml (chmod 600 both), then start:
   chmod 600 ${APP_ROOT}/.env ${APP_ROOT}/users/me/profile.yaml
   systemctl --user daemon-reload
   systemctl --user enable --now bodypilot.service
   # Switch Ubuntu Desktop back to pure headless multi-user mode once initialized:
   sudo systemctl set-default multi-user.target
EOF
