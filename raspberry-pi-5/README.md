# SSH and Wi-Fi switching on Raspberry Pi 5

SSH to the Pi at its address on a known Wi-Fi network, and switch networks over SSH with `pi-wifi`. When a saved network is out of range, NetworkManager keeps looking for it and rejoins when it returns.

## Install or upgrade

On a Pi with NetworkManager managing `wlan0`, run:

```sh
# From the root of your cloned repository
sudo apt install network-manager openssh-server python3-dbus
cd raspberry-pi-5
sudo ./install.sh
```

The installer enables OpenSSH at boot and adds `pi-wifi`. It keeps saved networks. Earlier versions started an open hotspot whenever the Pi had no network. Installing this version removes that hotspot.

Without the hotspot, a Pi that knows no network in range can only be reached by Ethernet, or with a screen and keyboard. Save a network you can always bring with you before taking the Pi anywhere.

## Move between networks

1. SSH to the Pi and run `pi-wifi`. Choose a network by number or press **a** to enter an SSID, including a hidden one. Press **r** to refresh the list. Browsing is read-only. When you confirm a switch the menu uses `sudo`. For a new personal network it also prompts privately for the Wi-Fi password.
2. Join the selected network on your laptop and reconnect with `ssh <pi-user>@<pi-hostname>.local`, or use the Pi's new IP from the router. A system job completes the switch after SSH disconnects. If the join fails, it tries to restore the previous connection.

Run `pi-wifi --list` for a quick look without prompting or scanning.

Saved profiles can include enterprise Wi-Fi. To add an enterprise profile, configure it with `sudo nmtui-edit`, then select it in `pi-wifi`. New personal networks are saved for future boots after the first successful join. For scripts, `pi-wifi --profile 'YOUR SAVED PROFILE'` and the existing `sudo pi-wifi-return 'YOUR SAVED PROFILE'` select a saved connection by its NetworkManager profile name.

## Check status

```sh
nmcli device status
ip -br -4 address
systemctl status ssh
journalctl -u rpi-wifi-return -b
```

## Verify a deployment

Run `/usr/bin/python3 -m unittest -v` from this directory. On the Pi, check `systemctl is-enabled ssh`, then open a second SSH connection to the LAN address. The scripts assume the built-in Wi-Fi interface is named `wlan0`.
