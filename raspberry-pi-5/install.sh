#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
if (( EUID != 0 )); then
    echo "Run sudo ./install.sh on the Pi." >&2
    exit 1
fi
umask 077
for tool in nmcli sshd; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. See README.md for dependencies." >&2; exit 1; }
done
/usr/bin/python3 -c 'import dbus'
systemctl is-active --quiet NetworkManager
if ! LC_ALL=C nmcli -g GENERAL.TYPE device show wlan0 | grep -qx wifi; then
    echo "The built-in wlan0 interface must be managed by NetworkManager." >&2
    exit 1
fi
exec 9>/run/lock/rpi-setup-install.lock
flock 9

# Remove the automatic hotspot that earlier versions installed.
old=/etc/rpi-setup/config.json
if [ -e "$old" ]; then
    hotspot=$(/usr/bin/python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["hotspot_uuid"])' "$old")
    if [ "$(LC_ALL=C nmcli -g GENERAL.CON-UUID device show wlan0)" = "$hotspot" ]; then
        echo "This Pi is on its old hotspot. Use pi-wifi to join another network, then run this again." >&2
        exit 1
    fi
    systemctl disable --now rpi-setup.service || true
    if nmcli connection show uuid "$hotspot" >/dev/null 2>&1; then nmcli connection delete uuid "$hotspot"; fi
fi
rm -f /etc/systemd/system/rpi-setup.service /etc/NetworkManager/dispatcher.d/90-rpi-setup /etc/polkit-1/rules.d/60-rpi-setup.rules
rm -rf /usr/local/lib/rpi-setup /etc/rpi-setup
systemctl daemon-reload
if id rpi-setup >/dev/null 2>&1; then userdel rpi-setup; fi

install -D -m 755 wifi_menu.py /usr/local/bin/pi-wifi
install -m 755 pi-wifi-return /usr/local/sbin/
systemctl enable --now ssh.service
systemctl is-active --quiet ssh.service
echo "SSH is on. Run pi-wifi to choose a network."
