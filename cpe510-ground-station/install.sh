#!/bin/bash
# Set up a Raspberry Pi 5 as the CPE510's ground station. Safe to run again.
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
if (( EUID == 0 )); then
    echo "Run ./install.sh as your normal user. It asks for sudo when needed." >&2
    exit 1
fi
for tool in nmcli nft iw ping; do
    PATH=$PATH:/usr/sbin command -v "$tool" >/dev/null || { echo "Missing $tool. See README.md." >&2; exit 1; }
done
/usr/bin/python3 -I -c "import dbus" 2>/dev/null || { echo "Missing python3-dbus. See README.md." >&2; exit 1; }
sudo -v

# Fixed address on the cable to the injector's LAN port.
if ! sudo nmcli -g connection.id connection show cpe-setup >/dev/null 2>&1; then
    sudo nmcli connection add type ethernet ifname eth0 con-name cpe-setup \
        ipv4.method manual ipv4.addresses 192.168.0.10/24 ipv4.never-default yes \
        ipv6.method disabled connection.autoconnect yes connection.autoconnect-priority 10
    sudo nmcli connection up cpe-setup || echo "Plug the cable into the injector's LAN port. The Pi will connect then."
fi

# Internet sharing.
sudo install -D -m 644 share.nft /etc/cpe510/share.nft
sudo install -m 644 cpe510-share.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable cpe510-share.service
sudo systemctl restart cpe510-share.service

# Monitor, under the current user. An existing config.json and logs are kept.
app=$HOME/cpe510
mkdir -p "$app" "$HOME/.local/bin" "$HOME/.config/systemd/user"
install -m 755 cpe.py web.py "$app/"
install -m 644 dashboard.html "$app/"
[ -e "$app/config.json" ] || install -m 644 config.json "$app/"
ln -sfn "$app/cpe.py" "$HOME/.local/bin/cpe"
install -m 644 cpe510.service "$HOME/.config/systemd/user/"
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable cpe510.service
systemctl --user restart cpe510.service

# Settings helper. It runs as root, so it's installed where only root can change it.
getent group cpe510-admin >/dev/null || sudo groupadd --system cpe510-admin
sudo install -D -m 755 admin.py /usr/local/lib/cpe510/admin.py
sudo install -m 644 cpe510-admin.service cpe510-admin.socket /etc/systemd/system/

# Dashboard on port 80, under the current user.
unit=$(mktemp)
trap 'rm -f -- "$unit"' EXIT
sed -e "s|@USER@|$USER|" -e "s|@UID@|$(id -u)|g" -e "s|@HOME@|$HOME|g" cpe510-web.service > "$unit"
sudo install -m 644 "$unit" /etc/systemd/system/cpe510-web.service
sudo systemctl daemon-reload
sudo systemctl enable cpe510-admin.socket cpe510-web.service
sudo systemctl stop cpe510-admin.service
sudo systemctl restart cpe510-admin.socket
sudo systemctl restart cpe510-web.service
echo "Dashboard: http://192.168.0.10 from any device on the CPE's network"
sudo test -e /etc/cpe510/pin || echo "Protect its settings with a PIN: sudo /usr/local/lib/cpe510/admin.py set-pin"
echo "Installed. Run: cpe   (log in again first if the command isn't found)"
