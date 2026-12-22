#!/usr/bin/python3 -I
"""Change this Pi's settings for the dashboard. Runs as root behind a socket that only the dashboard can open."""
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import uuid

import dbus

NM, BASE = "org.freedesktop.NetworkManager", "/org/freedesktop/NetworkManager"
WIFI, SECURITY = "802-11-wireless", "802-11-wireless-security"
CONFIG = json.loads(os.environ.get("CPE_ADMIN", "{}"))
CABLE, IFACE = CONFIG.get("interface", "eth0"), CONFIG.get("uplink", "wlan0")
CPE = CONFIG.get("cpe", "192.168.0.254")
SHARE = "cpe510-share.service"
PIN = Path("/etc/cpe510/pin")
PIN_TRIES, PIN_WAIT = 5, 300  # wrong PINs allowed, then seconds to wait


class Refused(Exception):
    """A request that can't be carried out. The text is shown to the user."""


class PinNeeded(Refused):
    """The PIN is missing or wrong."""


def scramble(pin, salt):
    return hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1).hex()


class PinLock:
    """Checks the PIN one try at a time, and pauses after several wrong ones."""

    def __init__(self):
        self.lock, self.wrong, self.until = threading.Lock(), 0, 0.0

    def check(self, pin):
        with self.lock:
            try:
                salt, wanted = PIN.read_text().split()
            except FileNotFoundError:
                return  # no PIN has been set
            if time.monotonic() < self.until:
                raise Refused("Too many wrong PINs. Try again in a few minutes.")
            if not pin:
                raise PinNeeded("Enter the PIN to change settings.")
            if isinstance(pin, str) and len(pin) <= 32 and hmac.compare_digest(scramble(pin, bytes.fromhex(salt)), wanted):
                self.wrong = 0
                return
            self.wrong += 1
            if self.wrong >= PIN_TRIES:
                self.wrong, self.until = 0, time.monotonic() + PIN_WAIT
            raise PinNeeded("That PIN is wrong.")


PINS = PinLock()


def set_pin():
    pin = getpass.getpass("New PIN, or leave empty for none: ") if sys.stdin.isatty() else sys.stdin.readline()
    pin = pin.strip()
    if not pin:
        PIN.unlink(missing_ok=True)
        return print("The dashboard no longer asks for a PIN.")
    if not re.fullmatch("[0-9]{4,12}", pin):
        raise SystemExit("Use 4 to 12 digits.")
    salt = os.urandom(16)
    PIN.parent.mkdir(exist_ok=True)
    temp = PIN.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(f"{salt.hex()} {scramble(pin, salt)}\n")
    temp.replace(PIN)
    print("PIN saved.")


def nm(*args, timeout=15):
    return subprocess.run(["/usr/bin/nmcli", "--colors", "no", *args], capture_output=True, text=True,
                          timeout=timeout, env={**os.environ, "LC_ALL": "C"})


def interface(path, name):
    return dbus.Interface(dbus.SystemBus().get_object(NM, path), name)


def saved():
    """Wi-Fi networks this Pi can join, newest use first."""
    found = []
    for path in interface(BASE + "/Settings", NM + ".Settings").ListConnections():
        try:
            profile = interface(path, NM + ".Settings.Connection").GetSettings()
            file = str(interface(path, dbus.PROPERTIES_IFACE).Get(NM + ".Settings.Connection", "Filename"))
        except dbus.DBusException:
            continue  # removed while listing
        wifi, con = profile.get(WIFI), profile["connection"]
        if wifi and wifi.get("mode", "infrastructure") == "infrastructure" and con.get("interface-name", IFACE) == IFACE:
            # Profiles under /run are rebuilt at boot from the Pi's first setup, so they can't be forgotten here.
            found.append({"uuid": str(con["uuid"]), "ssid": bytes(wifi["ssid"]), "used": int(con.get("timestamp", 0)),
                          "removable": file.startswith("/etc/")})
    return sorted(found, key=lambda p: -p["used"])


def active():
    return nm("-g", "GENERAL.CON-UUID", "device", "show", IFACE).stdout.strip().replace("--", "")


def cpe_mac():
    rows = subprocess.run(["/usr/sbin/ip", "-j", "neigh", "show", CPE, "dev", CABLE], capture_output=True, text=True).stdout
    return next((r.get("lladdr", "").lower() for r in json.loads(rows or "[]")), "")


def security(wpa, rsn, label):
    flags = (wpa + " " + rsn).lower().split()
    return next((kind for flag, kind in (("psk", "wpa-psk"), ("sae", "sae"), ("owe", "owe")) if flag in flags),
                "open" if label in ("", "--") else "other")


def nearby(rescan):
    """{ssid: {signal, security}}. The CPE510's own network is left out, because joining it would be a loop."""
    out = nm("-t", "-e", "no", "-f", "SSID-HEX,SIGNAL,WPA-FLAGS,RSN-FLAGS,SECURITY,BSSID", "device", "wifi", "list",
             "ifname", IFACE, "--rescan", "yes" if rescan else "no", timeout=25).stdout
    own, rows, ours = cpe_mac(), {}, set()
    for line in out.splitlines():
        try:
            code, signal, wpa, rsn, label, bssid = line.split(":", 5)
            ssid, signal = bytes.fromhex(code), int(signal)
        except ValueError:
            continue
        if own and bssid.lower() == own:
            ours.add(ssid)
        if any(ssid) and signal > rows.get(ssid, {"signal": -1})["signal"]:
            rows[ssid] = {"signal": signal, "security": security(wpa, rsn, label)}
    return {ssid: row for ssid, row in rows.items() if ssid not in ours}, ours


def name(ssid):
    text = ssid.decode("utf-8", errors="backslashreplace")
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def wifi_list(rescan=False):
    rows, ours = nearby(rescan)
    known, current = {}, active()
    for profile in saved():
        entry = known.setdefault(profile["ssid"], {"current": False, "removable": True})
        entry["current"] |= profile["uuid"] == current
        entry["removable"] &= profile["removable"]
    networks = [{"id": ssid.hex(), "name": name(ssid), "signal": rows.get(ssid, {}).get("signal"),
                 "security": rows.get(ssid, {}).get("security", "unknown"), "saved": ssid in known,
                 "current": known.get(ssid, {}).get("current", False), "removable": known.get(ssid, {}).get("removable", False)}
                for ssid in {**rows, **known} if ssid not in ours]
    return sorted(networks, key=lambda n: (not n["current"], n["signal"] is None, not n["saved"], -(n["signal"] or 0), n["name"]))


def read_ssid(value):
    try:
        ssid = bytes.fromhex(value)
    except (TypeError, ValueError):
        ssid = b""
    if not 1 <= len(ssid) <= 32 or not any(ssid):
        raise Refused("That network name can't be used.")
    return ssid


def ranges(device):
    rows = json.loads(subprocess.run(["/usr/sbin/ip", "-j", "-4", "addr", "show", "dev", device],
                                     capture_output=True, text=True).stdout or "[]")
    return [ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}").network for r in rows for a in r.get("addr_info", [])]


class Job:
    """One Wi-Fi change at a time, reported while it runs."""

    def __init__(self):
        self.lock, self.state = threading.Lock(), {"busy": False, "ok": None, "text": "", "n": 0}

    def start(self, ssid, password, hidden):
        rows, ours = nearby(False)
        if ssid in ours:
            raise Refused("That's the CPE510's own network. Choose a Wi-Fi that has internet.")
        kind = rows.get(ssid, {}).get("security") or ("wpa-psk" if password else "open")
        profiles = [p for p in saved() if p["ssid"] == ssid]
        if not password and not profiles and kind in ("wpa-psk", "sae"):
            raise Refused("Enter the Wi-Fi password.")
        if not profiles and kind == "other":
            raise Refused("This network needs a username or an older kind of security. Set it up on the Pi with: sudo nmtui")
        if password and kind == "wpa-psk" and not (8 <= len(password.encode()) <= 63 or re.fullmatch("[0-9a-fA-F]{64}", password)):
            raise Refused("A Wi-Fi password has 8 to 63 characters.")
        if not self.lock.acquire(blocking=False):
            raise Refused("Another Wi-Fi change is still running.")
        self.state = {"busy": True, "ok": None, "text": f"Joining {name(ssid)}…", "n": self.state["n"] + 1}
        threading.Thread(target=self.run, args=(ssid, password, hidden, kind, profiles), daemon=True).start()

    def run(self, *args):
        try:
            ok, text = change(*args)
        except Exception as error:  # the Pi must report a failure rather than stay "busy"
            print("Wi-Fi change failed:", type(error).__name__, flush=True)
            ok, text = False, "Something went wrong. Check the current Wi-Fi and try again."
        self.state = {**self.state, "busy": False, "ok": ok, "text": text}
        self.lock.release()


def change(ssid, password, hidden, kind, profiles):
    """Join a network. On any failure, return to the previous one and keep nothing new."""
    previous, label = active(), name(ssid)
    fresh = None
    if password or not profiles:
        fresh = str(uuid.uuid4())
        profile = {"connection": {"id": label, "uuid": fresh, "type": WIFI, "interface-name": IFACE, "autoconnect": dbus.Boolean(False)},
                   WIFI: {"ssid": dbus.ByteArray(ssid), "mode": "infrastructure", "hidden": dbus.Boolean(hidden)},
                   "ipv4": {"method": "auto"}, "ipv6": {"method": "auto"}}
        if kind != "open":
            profile[SECURITY] = {"key-mgmt": kind, **({"psk": password} if password else {})}
        # Over D-Bus, the password never appears in a command line. It isn't saved until the network works.
        interface(BASE + "/Settings", NM + ".Settings").AddConnectionUnsaved(profile)
    target = fresh or next((p["uuid"] for p in profiles if p["uuid"] == previous), profiles[0]["uuid"])
    if target == previous:
        return True, f"Already connected to {label}."
    in_range = ssid in nearby(False)[0]
    problem = attempt(target)
    if problem == GONE and in_range:
        problem = UNSURE  # NetworkManager also says "not found" after a refused password
    if problem is None and any(a.overlaps(b) for a in ranges(IFACE) for b in ranges(CABLE)):
        problem = "it uses the same addresses as the CPE510"
    if problem is None:
        if fresh:
            nm("connection", "modify", "uuid", fresh, "connection.autoconnect", "yes")
            for old in profiles:
                if old["removable"]:
                    nm("connection", "delete", "uuid", old["uuid"])
        return True, f"Connected to {label}."
    if fresh:
        nm("connection", "delete", "uuid", fresh)
    if not previous:
        nm("device", "disconnect", IFACE)
        return False, f"Couldn't use {label}: {problem}."
    back = attempt(previous) is None
    return False, f"Couldn't use {label}: {problem}. " + ("Back on the previous Wi-Fi." if back else "The previous Wi-Fi isn't answering either.")


GONE, UNSURE = "it's out of range", "the password may be wrong or the signal too weak"


def attempt(target):
    """Activate a saved profile. Returns None, or what went wrong."""
    try:
        done = nm("-w", "45", "connection", "up", "uuid", target, "ifname", IFACE, timeout=60)
    except subprocess.TimeoutExpired:
        return "it didn't answer"
    if done.returncode == 0:
        return None
    for clue, text in (("Secrets were required", "the password looks wrong"), ("could not be found", GONE),
                       ("IP configuration", "it didn't give this Pi an address")):
        if clue in done.stderr:
            return text
    return UNSURE


JOB = Job()


def forget(ssid):
    profiles = [p for p in saved() if p["ssid"] == ssid]
    if any(p["uuid"] == active() for p in profiles):
        raise Refused(f"{socket.gethostname()} is using this Wi-Fi. Switch to another one first.")
    if not any(p["removable"] for p in profiles):
        raise Refused("This Wi-Fi came with the Pi's first setup and can't be removed here.")
    for profile in profiles:
        if profile["removable"]:
            nm("connection", "delete", "uuid", profile["uuid"])


def systemctl(*args):
    if subprocess.run(["/usr/bin/systemctl", *args], capture_output=True, timeout=20).returncode:
        raise Refused("The Pi couldn't make that change.")


def handle(request):
    do = request.get("do")
    if do == "list":
        return {"networks": wifi_list(bool(request.get("rescan"))) if not JOB.state["busy"] else None, "job": JOB.state}
    if do == "job":
        return {"job": JOB.state}
    PINS.check(request.get("pin"))
    if do == "join":
        password = request.get("password") or ""
        if not isinstance(password, str) or len(password) > 128 or not password.isprintable():
            raise Refused("That password can't be used.")
        JOB.start(read_ssid(request.get("id")), password, bool(request.get("hidden")))
        return {"job": JOB.state}
    if do == "forget":
        forget(read_ssid(request.get("id")))
    elif do == "sharing":
        systemctl("enable" if request.get("on") is True else "disable", "--now", SHARE)
    elif do in ("restart", "shutdown"):
        # Reply first, then go down.
        threading.Timer(2, systemctl, ["reboot" if do == "restart" else "poweroff"]).start()
    else:
        raise Refused("Unknown request.")
    return {}


def serve(connection):
    with connection:
        connection.settimeout(10)
        try:
            with connection.makefile("rb") as f:
                request = json.loads(f.readline(4096))
            reply = {"ok": True, **handle(request)}
        except Refused as error:
            reply = {"ok": False, "text": str(error), "pin": isinstance(error, PinNeeded)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, dbus.DBusException, subprocess.TimeoutExpired) as error:
            print("request failed:", type(error).__name__, flush=True)
            reply = {"ok": False, "text": "The Pi couldn't do that. Try again."}
        try:
            connection.sendall(json.dumps(reply).encode() + b"\n")
        except OSError:
            pass


def main():
    listener = socket.socket(fileno=3)  # opened by cpe510-admin.socket, which limits who can connect
    while True:
        threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()


if __name__ == "__main__":
    set_pin() if sys.argv[1:] == ["set-pin"] else main()
