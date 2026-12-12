#!/usr/bin/env bash
# Jarvis satellite installer: Linux Voice Assistant + Jarvis patches, wake words and sounds.
# Run on a fresh Raspberry Pi OS / Debian 13 as the satellite user (not root), with sudo rights:
#   git clone https://github.com/Dinitroll/jarvis-checks.git && cd jarvis-checks/satellite
#   ./install.sh "Jarvis Kitchen" http://192.168.68.113
set -euo pipefail
NAME="${1:?usage: ./install.sh \"Jarvis Room\" [HA_URL]}"
HA_URL="${2:-http://homeassistant.local}"
HERE="$(cd "$(dirname "$0")" && pwd)"
LVA="$HOME/linux-voice-assistant"
LVA_COMMIT="b6635b0c6ff9c27425dab0763afc4f2ca54186be"   # tested with the patch
U="$(id -un)"; UID_="$(id -u)"

echo "== packages"
sudo apt-get update -y
sudo apt-get install -y git python3 python3-venv python3-dev build-essential \
  pipewire pipewire-pulse wireplumber pulseaudio-utils alsa-utils libportaudio2 libmpv-dev

echo "== audio as user services, alive without login"
sudo loginctl enable-linger "$U"
systemctl --user enable --now pipewire pipewire-pulse wireplumber || true

echo "== Linux Voice Assistant @ $LVA_COMMIT"
[ -d "$LVA" ] || git clone https://github.com/OHF-Voice/linux-voice-assistant.git "$LVA"
cd "$LVA"
git fetch -q origin && git checkout -q "$LVA_COMMIT"
script/setup
git apply "$HERE/jarvis-lva.patch"

echo "== wake words and sounds"
mkdir -p wakewords/custom/openwakeword "$HOME/jarvis-sounds"
cp "$HERE"/wakewords/* wakewords/custom/openwakeword/
cp "$HERE"/sounds/* "$HOME/jarvis-sounds/"
cp "$HERE"/jarvis-sounds.py "$HERE"/jarvis-volume.py "$HOME/"
( crontab -l 2>/dev/null | grep -v jarvis- ;
  echo "@reboot HA_URL=$HA_URL /usr/bin/python3 $HOME/jarvis-sounds.py >/dev/null 2>&1";
  echo "@reboot /usr/bin/python3 $HOME/jarvis-volume.py >/dev/null 2>&1" ) | crontab -

echo "== service"
sudo tee /etc/systemd/system/linux-voice-assistant.service >/dev/null <<UNIT
[Unit]
Description=Linux-Voice-Assistant ($NAME)
After=network-online.target user@$UID_.service
Wants=network-online.target

[Service]
Type=simple
User=$U
WorkingDirectory=$LVA
Environment=PATH=$LVA/.venv/bin:/usr/bin:/bin
Environment=CLIENT_NAME="$NAME"
Environment=PULSE_SERVER="/run/user/$UID_/pulse/native"
Environment=XDG_RUNTIME_DIR="/run/user/$UID_"
Environment=PULSE_COOKIE="$LVA/tmp_pulse_cookie"
Environment=PREFERENCES_FILE="$LVA/preferences.json"
Environment=WAKE_MODEL="hey_jarvis"
ExecStart=$LVA/docker-entrypoint.sh
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now linux-voice-assistant
nohup env HA_URL="$HA_URL" python3 "$HOME/jarvis-sounds.py" >/dev/null 2>&1 &
nohup python3 "$HOME/jarvis-volume.py" >/dev/null 2>&1 &
echo "== done. In HA: Settings → Devices → ESPHome should discover \"$NAME\" (port 6053). Add it, pick pipeline «Джарвис»."
