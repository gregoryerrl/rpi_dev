# CPE510 ground station

A Raspberry Pi 5 stays cabled to a TP-Link CPE510 on the ground. It monitors the drone link and shares its own Wi-Fi internet with the CPE's network. The CPE510 is the 5 GHz access point that the drone's Pi and the laptop join. That link keeps working without this Pi or any internet.

```text
internet ── any Wi-Fi ── ground Pi ── cable ── injector ── CPE510 ── 5 GHz ── drone Pi, laptop, phone
```

This directory is for the ground Pi only. Don't run the installer on the drone's Pi.

| Device | Address |
| --- | --- |
| CPE510 (PharOS) | `192.168.0.254` |
| Ground Pi, by cable | `192.168.0.10` |
| Drone Pi | `192.168.0.3` |
| Laptops and phones, from the CPE's DHCP | `192.168.0.100` to `192.168.0.199` |

## Install on the ground Pi

This needs Raspberry Pi OS Trixie with NetworkManager. Connect the injector's **LAN** port to the Pi. The powered **PoE** port goes only to the CPE510.

```sh
sudo apt install network-manager nftables iw iputils-ping
cd cpe510-ground-station
./install.sh
```

## Configure the CPE510

Tested on a CPE510 v3.20 with PharOS 2.2.2. To open PharOS from a computer on the same Wi-Fi as the Pi, run the command below and browse to `https://127.0.0.1:8443`. The CPE uses a self-signed certificate.

```sh
ssh -N -L 8443:192.168.0.254:443 <pi-user>@<pi-address>
```

| Setting | Value |
| --- | --- |
| Mode | Access Point |
| Region | Your country |
| Channel | 36 at 20 MHz |
| Security | WPA2-PSK with AES |
| SSID broadcast | On |
| Distance | 1 km for a 500 m link |
| MAXtream | Off, since it blocks ordinary Wi-Fi devices |
| DHCP pool | `192.168.0.100` to `192.168.0.199` |
| DHCP gateway | `192.168.0.10` |
| DHCP DNS | `1.1.1.1` |

Click **Apply**, then **Save**. Settings that aren't saved can be lost with the power. If the Pi can't see the network on another channel, check `iw phy`. A nearby router's country setting can disable channels 149 to 165.

## Dashboard

Open `http://192.168.0.10` from any device on the CPE's network. `http://<pi-hostname>.local` also works on most devices. It shows the drone link, connected devices, internet, recent events and the Pi's health, and it saves range-test results by distance. It works without internet.

There is no login. Anyone with the CPE's Wi-Fi password can view the page, rename devices and save range tests. It can't change any other setting. The server listens only on the cable to the CPE and on the Pi itself, so the Wi-Fi the Pi has joined can't open it. From that Wi-Fi, run `ssh -N -L 8080:localhost:80 <pi-user>@<pi-address>` and open `http://localhost:8080`.

A link counts as weak at 10% loss or 150 ms delay over 20 seconds. To add a button for the drone's own page, set `drone_page` in `~/cpe510/config.json`, for example `http://192.168.0.3:8000`, then run `sudo systemctl restart cpe510-web`.

## Commands

- `cpe` shows the cable, CPE, drone, internet source and connected devices.
- `cpe watch` prints delay and loss every second for range tests.
- `cpe log` shows when the cable, CPE or drone went up or down.

Per-minute results are in `~/cpe510/logs/`. A Pi 5 without an RTC battery has the wrong time after starting offline. In that case `clock_ok` is 0 and `uptime_s` is the time to trust. The monitor doesn't measure signal strength. Use PharOS for that.

From the CPE's network, SSH to the ground Pi at `192.168.0.10`. From the Pi's other Wi-Fi, reach the drone with `ssh -J <pi-user>@<pi-address> <drone-user>@192.168.0.3`.

## Internet sharing

The Pi shares whichever Wi-Fi `wlan0` has joined. Devices on the CPE's network get internet only. They can't reach other devices on that Wi-Fi, and those devices can't reach the drone network. Change the source with `sudo nmtui`.

A Wi-Fi that uses `192.168.0.x` addresses can't be shared, because the CPE uses that range. `cpe` reports this. To stop sharing, run `sudo systemctl disable --now cpe510-share`.

## Change and verify

```sh
python3 -m unittest -v
sudo ./test_share.sh
```

The second command checks the sharing rules in temporary network namespaces and leaves the real interfaces alone. Run `./install.sh` again to apply changes. It keeps `~/cpe510/config.json`, device names and the logs. Interface names and addresses also appear in `share.nft` and `install.sh`.
