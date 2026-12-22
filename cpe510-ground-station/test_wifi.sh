#!/bin/bash
# Check Wi-Fi switching with virtual radios. The real Wi-Fi stays connected. Run with sudo.
set -eu
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
if [ -d /sys/module/mac80211_hwsim ]; then echo "Virtual radios are already in use." >&2; exit 1; fi
before=$(ls /sys/class/net)
clean() {
    nmcli -t -f UUID,NAME connection show | grep -E ':cpetest-' | cut -d: -f1 | xargs -r -n1 nmcli connection delete uuid >/dev/null 2>&1 || true
    modprobe -r mac80211_hwsim || true
}
trap clean EXIT
modprobe mac80211_hwsim radios=3
sleep 3
mapfile -t radios < <(comm -13 <(sort <<<"$before") <(ls /sys/class/net | sort) | grep '^wlan')
[ "${#radios[@]}" -eq 3 ] || { echo "Expected 3 virtual radios, got: ${radios[*]}" >&2; exit 1; }
ap() { # radio name channel address
    nmcli connection add type wifi ifname "$1" con-name "cpetest-ap-$2" autoconnect no ssid "cpetest-$2" mode ap 802-11-wireless.band bg \
        802-11-wireless.channel "$3" wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$2-password" ipv4.method shared ipv4.addresses "$4" ipv6.method disabled >/dev/null
    nmcli -w 20 connection up "cpetest-ap-$2" >/dev/null
}
ap "${radios[1]}" one 1 10.77.1.1/24
ap "${radios[2]}" two 6 10.77.2.1/24
CPE_ADMIN="{\"uplink\": \"${radios[0]}\"}" python3 -B - <<'PY'
import glob
import time
import admin

ONE, TWO = b"cpetest-one", b"cpetest-two"


def join(ssid, password=""):
    started = time.monotonic()
    admin.handle({"do": "join", "id": ssid.hex(), "password": password})
    while admin.JOB.state["busy"]:
        time.sleep(.2)
    return admin.JOB.state["ok"], admin.JOB.state["text"], round(time.monotonic() - started)


def check(name, good, detail=""):
    print("ok  " if good else "FAIL", name, detail)
    return good


def files(ssid):
    return [f for f in glob.glob("/etc/NetworkManager/system-connections/*") if "ssid=" + ssid.decode() in open(f).read() and "mode=ap" not in open(f).read()]


for _ in range(5):
    names = {n["name"]: n for n in admin.wifi_list(rescan=True)}
    if {"cpetest-one", "cpetest-two"} <= names.keys():
        break
    time.sleep(2)
good = [check("both networks are found", {"cpetest-one", "cpetest-two"} <= names.keys())]
got = join(ONE, "one-password")
good.append(check("joins a new network and saves it", got[0] and len(files(ONE)) == 1, got))
got = join(TWO, "wrong-password")
here = next((n["name"] for n in admin.wifi_list() if n["current"]), None)
good.append(check("a wrong password returns to the first network", not got[0] and here == "cpetest-one" and "password" in got[1] and "Back on" in got[1], got))
good.append(check("a wrong password saves nothing", not files(TWO)))
got = join(TWO, "two-password")
good.append(check("switches to the second network", got[0], got))
got = join(ONE)
good.append(check("goes back without asking for the password", got[0], got))
admin.handle({"do": "forget", "id": TWO.hex()})
good.append(check("forgets a network", not files(TWO)))
raise SystemExit(not all(good))
PY
