#!/usr/bin/python3
"""Monitor the CPE510 link and show its state. Usage: cpe [status|watch|log [N]]"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

HOME = Path(__file__).resolve().parent
LOGS = HOME / "logs"
STATE = Path(os.environ.get("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())) / "cpe510.json"
DOWN_AFTER = 3  # consecutive missed replies
HISTORY = 900  # seconds of single pings kept in memory for the dashboard
FIELDS = ["time", "clock_ok", "uptime_s", "target", "sent", "received", "loss_pct", "avg_ms", "max_ms"]


def load_config():
    return json.loads((HOME / "config.json").read_text())


def ping(ip, interface, wait=1):
    """Round-trip time in ms, or None. Bound to the cable so home Wi-Fi can't answer."""
    try:
        out = subprocess.run(["/usr/bin/ping", "-n", "-c1", "-W", str(wait), "-I", interface, ip],
                             capture_output=True, text=True, timeout=wait + 2).stdout
    except subprocess.TimeoutExpired:
        return None
    match = re.search(r"time=([\d.]+) ms", out)
    return float(match[1]) if match else None


def cable_ok(interface):
    try:
        return Path(f"/sys/class/net/{interface}/carrier").read_text().strip() == "1"
    except OSError:
        return False


def clock_ok():
    return Path("/run/systemd/timesync/synchronized").exists()


def uptime():
    return int(float(Path("/proc/uptime").read_text().split()[0]))


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Link:
    """Up/down state and per-minute totals for one target."""

    def __init__(self):
        self.up = None  # unknown until the first reply or DOWN_AFTER misses
        self.missed = 0
        self.last_ms = None
        self.last_seen = None  # uptime of the latest reply
        self.recent = deque(maxlen=HISTORY)
        self.reset()

    def reset(self):
        self.sent, self.times = 0, []

    def add(self, ms, at=0):
        """Record one ping. Returns "up" or "down" when the state changes."""
        self.sent += 1
        self.last_ms = ms
        self.recent.append((at, ms))
        if ms is not None:
            self.last_seen = at
            self.times.append(ms)
            self.missed = 0
            if self.up is not True:
                self.up = True
                return "up"
        else:
            self.missed += 1
            if self.missed >= DOWN_AFTER and self.up is not False:
                was_known, self.up = self.up is not None, False
                return "down" if was_known else None
        return None

    def summary(self):
        got = len(self.times)
        return {"sent": self.sent, "received": got,
                "loss_pct": round(100 * (self.sent - got) / self.sent, 1) if self.sent else "",
                "avg_ms": round(sum(self.times) / got, 2) if got else "",
                "max_ms": round(max(self.times), 2) if got else ""}


def event(text):
    LOGS.mkdir(exist_ok=True)
    flag = "" if clock_ok() else " (clock not set)"
    with open(LOGS / "events.log", "a") as f:
        f.write(f"{now()}{flag} +{uptime()}s {text}\n")
    print(text, flush=True)


def write_minute(links, keep_days):
    LOGS.mkdir(exist_ok=True)
    path = LOGS / f"link-{datetime.now():%Y-%m-%d}.csv"
    new = not path.exists()
    with open(path, "a", newline="") as f:
        out = csv.DictWriter(f, FIELDS)
        if new:
            out.writeheader()
        for name, link in links.items():
            # An absent drone would otherwise fill the card with 100% loss rows.
            if link.times or link.up or name == "cpe":
                out.writerow({"time": now(), "clock_ok": int(clock_ok()), "uptime_s": uptime(),
                              "target": name, **link.summary()})
            link.reset()
    if new:
        for old in sorted(LOGS.glob("link-????-??-??.csv"))[:-keep_days]:
            old.unlink()


def monitor():
    config = load_config()
    interface, targets = config["interface"], config["targets"]
    links = {name: Link() for name in targets}
    cable = None
    event("monitor started")
    minute_end = time.monotonic() + 60
    with ThreadPoolExecutor(len(targets)) as pool:
        while True:
            started = time.monotonic()
            plugged = cable_ok(interface)
            if plugged != cable:
                if cable is not None or not plugged:
                    event("cable to injector " + ("connected" if plugged else "UNPLUGGED"))
                cable = plugged
            for name, ms in zip(targets, pool.map(lambda ip: ping(ip, interface), targets.values())):
                change = links[name].add(ms, uptime())
                if change:
                    event(f"{name} {change}")
            temp = STATE.with_suffix(".tmp")
            temp.write_text(json.dumps({"uptime": uptime(), "cable": plugged, "links": {
                n: {"up": l.up, "ms": l.last_ms, "last_seen": l.last_seen, "recent": list(l.recent)}
                for n, l in links.items()}}))
            temp.replace(STATE)
            if time.monotonic() >= minute_end:
                write_minute(links, config["keep_days"])
                minute_end = time.monotonic() + 60
            time.sleep(max(0, 1 - (time.monotonic() - started)))


def devices(config):
    """Addresses in the DHCP pool that answer ping or ARP."""
    first, last = (int(ipaddress.ip_address(a)) for a in config["dhcp_pool"])
    pool = [str(ipaddress.ip_address(n)) for n in range(first, last + 1)]
    with ThreadPoolExecutor(50) as workers:
        times = dict(zip(pool, workers.map(lambda ip: ping(ip, config["interface"]), pool)))
    rows = json.loads(subprocess.run(["/usr/sbin/ip", "-j", "neigh", "show", "dev", config["interface"]],
                                     capture_output=True, text=True).stdout or "[]")
    arp = {r["dst"] for r in rows if "REACHABLE" in r.get("state", [])}
    return [(ip, times[ip]) for ip in pool if times[ip] is not None or ip in arp]


def networks(interface):
    rows = json.loads(subprocess.run(["/usr/sbin/ip", "-j", "-4", "addr", "show", "dev", interface],
                                     capture_output=True, text=True).stdout or "[]")
    return [ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}").network
            for r in rows for a in r.get("addr_info", [])]


def uplink(config):
    """The Wi-Fi internet shared with the CPE network, as (state, Wi-Fi name, signal in dBm)."""
    device = config["uplink"]
    link = subprocess.run(["/usr/sbin/iw", "dev", device, "link"], capture_output=True, text=True).stdout
    name, signal = re.search(r"SSID: (.*)", link), re.search(r"signal: (-?\d+)", link)
    name, signal = name[1] if name else None, int(signal[1]) if signal else None
    if subprocess.run(["/usr/bin/systemctl", "is-active", "-q", "cpe510-share"]).returncode:
        return "off", name, signal
    wifi = networks(device)
    if not wifi:
        return "no_wifi", name, signal
    if any(a.overlaps(b) for a in wifi for b in networks(config["interface"])):
        return "conflict", name, signal
    return "no_internet" if ping("1.1.1.1", device, 2) is None else "shared", name, signal


def internet(config):
    state, name, _ = uplink(config)
    return {"off": "not shared (sudo systemctl start cpe510-share)",
            "no_wifi": "Pi has no Wi-Fi connection to share",
            "conflict": "BLOCKED: this Wi-Fi uses the same 192.168.0.x range as the CPE. Use another Wi-Fi.",
            "no_internet": f"NO INTERNET from {name}", "shared": f"shared from {name}"}[state]


def status():
    config = load_config()
    try:
        state = json.loads(STATE.read_text())
        running = uptime() - state["uptime"] < 15
    except (OSError, ValueError, KeyError):
        running = False
    print("Monitor:", "running" if running else "NOT RUNNING (systemctl --user restart cpe510)")
    print("Cable:  ", "connected" if cable_ok(config["interface"]) else "UNPLUGGED")
    for name, ip in config["targets"].items():
        ms = ping(ip, config["interface"])
        print(f"{name.capitalize() + ':':8} {ip:15}", "no reply" if ms is None else f"up, {ms:.1f} ms")
    print("Internet:", internet(config))
    found = devices(config)
    print(f"Other devices on the CPE network: {len(found) or 'none'}")
    for ip, ms in found:
        print(f"         {ip:15}", "connected, ignores ping" if ms is None else f"{ms:.1f} ms")
    if not clock_ok():
        print("Clock:   not set from the internet, so log times may be wrong")


def watch():
    config = load_config()
    targets = config["targets"]
    recent = {name: deque(maxlen=20) for name in targets}
    print("Loss is over the last 20 pings. Ctrl+C stops.")
    try:
        with ThreadPoolExecutor(len(targets)) as pool:
            while True:
                started = time.monotonic()
                cells = []
                for name, ms in zip(targets, pool.map(lambda ip: ping(ip, config["interface"]), targets.values())):
                    recent[name].append(ms)
                    loss = 100 * list(recent[name]).count(None) / len(recent[name])
                    cells.append(f"{name}: {'no reply' if ms is None else f'{ms:.1f} ms':>9}  loss {loss:3.0f}%")
                print(now()[11:], " | ".join(cells), flush=True)
                time.sleep(max(0, 1 - (time.monotonic() - started)))
    except KeyboardInterrupt:
        print()


def show_log(count):
    try:
        print("\n".join((LOGS / "events.log").read_text().splitlines()[-count:]))
    except FileNotFoundError:
        print("No events recorded yet.")


def main(args):
    command = args[0] if args else "status"
    if command == "status":
        status()
    elif command == "watch":
        watch()
    elif command == "log" and (len(args) < 2 or args[1].isdigit()):
        show_log(int(args[1]) if len(args) > 1 else 20)
    elif command == "monitor":
        monitor()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
