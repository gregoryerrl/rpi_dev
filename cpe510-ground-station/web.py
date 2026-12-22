#!/usr/bin/python3
"""Serve the drone link dashboard to devices on the CPE510 network. No login, so it can't change settings."""
import csv
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import cpe

PORT = int(os.environ.get("CPE_WEB_PORT", 80))
DEVICES = cpe.HOME / "devices.json"
MARKS = cpe.LOGS / "range-tests.csv"
MARK_FIELDS = ["time", "clock_ok", "uptime_s", "metres", "loss_pct", "avg_ms"]
ONLINE_FOR = 60  # seconds a device stays listed after its last answer. Phones sleep.
PI_PREFIXES = ("2c:cf:67", "d8:3a:dd", "88:a2:9e", "dc:a6:32", "e4:5f:01", "28:cd:c1", "b8:27:eb", "98:fe:54")
EVENTS = {"cpe up": "CPE510 connected", "cpe down": "CPE510 stopped answering",
          "drone up": "Drone connected", "drone down": "Drone link lost", "monitor started": "Monitor started",
          "cable to injector connected": "Cable to the CPE510 connected",
          "cable to injector UNPLUGGED": "Cable to the CPE510 lost its link"}


def window(link, seconds, now):
    """Loss and average delay over the last few seconds."""
    pings = [ms for at, ms in link.get("recent", []) if now - at <= seconds]
    got = [ms for ms in pings if ms is not None]
    return {"loss": round(100 * (len(pings) - len(got)) / len(pings)) if pings else None,
            "ms": round(sum(got) / len(got), 1) if got else None}


def quality(link, recent):
    if recent["loss"] is None:
        return "unknown"  # no pings lately, so the monitor isn't running
    if not link.get("up"):
        return "lost" if link.get("last_seen") is not None else "absent"
    return "weak" if recent["loss"] >= 10 or recent["ms"] is None or recent["ms"] > 150 else "good"


def headline(state, drone, now):
    """The one thing the user should know, and what to do about it."""
    if state is None or now - state["uptime"] > 15:
        return "bad", "The monitor has stopped", "On the ground Pi, run: systemctl --user restart cpe510"
    if not state["cable"]:
        return "bad", "The CPE510 cable is unplugged", "Connect the injector's LAN port to the ground Pi."
    if not state["links"]["cpe"]["up"]:
        return "bad", "The CPE510 isn't answering", "Check that its power light is on. It needs about two minutes to start."
    if drone == "lost":
        ago = now - state["links"]["drone"]["last_seen"]
        return "bad", "Drone link lost", f"Last reply {duration(ago)} ago. Point the CPE510 at the drone or bring it closer."
    if drone == "absent":
        return "idle", "Ready for the drone", "The CPE510 is working. The drone hasn't connected yet."
    if drone == "weak":
        return "warn", "The drone link is weak", "Point the CPE510 at the drone or bring it closer."
    return "good", "Everything is working", "The drone is connected with a steady link."


def duration(seconds):
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} seconds"
    if seconds < 5400:
        return f"{round(seconds / 60)} minutes"
    return f"{round(seconds / 3600)} hours" if seconds < 129600 else f"{round(seconds / 86400)} days"


def bucket(samples, span, step):
    """Group (age, sent, received, total ms) samples into evenly spaced points, oldest first."""
    slots = {}
    for age, sent, got, total in samples:
        if 0 <= age < span:
            slot = slots.setdefault(int(age // step), [0, 0, 0.0])
            for i, value in enumerate((sent, got, total)):
                slot[i] += value
    return [{"age": n * step, "ms": round(total / got, 1) if got else None, "loss": round(100 * (sent - got) / sent)}
            for n, (sent, got, total) in sorted(slots.items(), reverse=True) if sent]


def live_history(link, now):
    return bucket(((now - at, 1, ms is not None, ms or 0) for at, ms in link.get("recent", [])), 900, 5)


def day_history(target, now):
    samples = []
    for path in sorted(cpe.LOGS.glob("link-????-??-??.csv"))[-2:]:
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                try:
                    if row["target"] == target:
                        age = (now - datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S")).total_seconds()
                        got = int(row["received"])
                        samples.append((age, int(row["sent"]), got, got * float(row["avg_ms"] or 0)))
                except (KeyError, TypeError, ValueError):
                    continue  # a line cut short by a power loss
    return bucket(samples, 86400, 600)


def events(count=40):
    try:
        lines = (cpe.LOGS / "events.log").read_text(errors="replace").splitlines()[-count:]
    except FileNotFoundError:
        return []
    found = []
    for line in reversed(lines):
        match = re.fullmatch(r"(\S+ \S+)( \(clock not set\))? \+\d+s (.*)", line)
        if match:
            found.append({"time": match[1], "clock_ok": not match[2], "text": EVENTS.get(match[3], match[3])})
    return found


def marks():
    try:
        with open(MARKS, newline="") as f:
            return list(csv.DictReader(f))[-20:][::-1]
    except FileNotFoundError:
        return []


def guess_kind(mac, agent=""):
    for word, kind in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android device"), ("Macintosh", "Mac"),
                       ("Windows", "Windows PC"), ("CrOS", "Chromebook"), ("Linux", "Linux computer")):
        if word in agent:
            return kind
    return "Raspberry Pi" if mac.startswith(PI_PREFIXES) else ""


def clean_name(value):
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())[:40]


class Devices:
    """Everything seen on the CPE network. Names and types are remembered."""

    def __init__(self, config):
        self.config, self.lock, self.quiet = config, threading.Lock(), True
        try:
            self.known = json.loads(DEVICES.read_text())
        except (FileNotFoundError, ValueError):
            self.known = {}
        self.live = {}  # mac: {"ip", "seen", "online"}
        first, last = (int(ipaddress.ip_address(a)) for a in config["dhcp_pool"])
        self.addresses = sorted({str(ipaddress.ip_address(n)) for n in range(first, last + 1)}
                                | set(config["targets"].values()) | {"192.168.0.%d" % n for n in range(2, 21)})
        self.addresses = [a for a in self.addresses if a != config["targets"]["cpe"]]

    def save(self):
        temp = DEVICES.with_suffix(".tmp")
        temp.write_text(json.dumps(self.known, indent=1))
        temp.replace(DEVICES)

    def title(self, mac, ip):
        known = self.known.get(mac, {})
        role = "Drone" if ip == self.config["targets"]["drone"] else ""
        return known.get("name") or role or known.get("kind") or "Unnamed device"

    def seen(self, mac, ip, at, agent=""):
        if ip == self.config["targets"]["cpe"]:
            return
        joined = None
        with self.lock:
            entry = self.live.setdefault(mac, {"online": False})
            entry.update(ip=ip, seen=at)
            kind = guess_kind(mac, agent)
            if len(self.known) < 500 and (mac not in self.known or kind and kind != self.known[mac].get("kind")
                                          and (agent or not self.known[mac].get("kind"))):
                self.known.setdefault(mac, {})["kind"] = kind
                self.save()
            if not entry["online"]:
                entry["online"] = True
                joined = f"{self.title(mac, ip)} joined ({ip})"
        if joined and not self.quiet:
            cpe.event(joined)

    def expire(self, at):
        left = []
        with self.lock:
            for mac, entry in self.live.items():
                if entry["online"] and at - entry["seen"] > ONLINE_FOR:
                    entry["online"] = False
                    left.append(f"{self.title(mac, entry['ip'])} left ({entry['ip']})")
        for text in left:
            cpe.event(text)

    def rename(self, mac, name):
        with self.lock:
            if mac not in self.known:
                return False
            self.known[mac]["name"] = clean_name(name)
            self.save()
            return True

    def listing(self, at, viewer):
        with self.lock:
            return sorted(({"mac": mac, "ip": e["ip"], "name": self.title(mac, e["ip"]),
                            "kind": self.known.get(mac, {}).get("kind", ""), "you": e["ip"] == viewer}
                           for mac, e in self.live.items() if e["online"]),
                          key=lambda d: ipaddress.ip_address(d["ip"]))

    def run(self):
        """Prompt each address, then read which ones the kernel resolved. Works for devices that ignore ping."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.config["interface"].encode())
            for turn in range(10**12):
                if turn % 3 == 0:
                    for address in self.addresses:
                        try:
                            sock.sendto(b"", (address, 9))
                        except OSError:
                            pass  # cable unplugged, or that device just left
                time.sleep(5)
                for mac, ip in neighbours(self.config["interface"]).items():
                    self.seen(mac, ip, time.monotonic())
                self.expire(time.monotonic())
                self.quiet = self.quiet and turn < 5


def neighbours(interface):
    out = subprocess.run(["/usr/sbin/ip", "-j", "-4", "neigh", "show", "dev", interface],
                         capture_output=True, text=True).stdout
    return {r["lladdr"]: r["dst"] for r in json.loads(out or "[]") if "REACHABLE" in r["state"] and "lladdr" in r}


class Station:
    """Slow measurements of the Pi and its internet, refreshed in the background."""

    def __init__(self, config):
        self.config, self.data = config, {}

    def counters(self):
        base = f"/sys/class/net/{self.config['interface']}/statistics/"
        return [int(open(base + n).read()) for n in ("tx_bytes", "rx_bytes")]

    def run(self):
        before, at, busy = self.counters(), time.monotonic(), cpu_times()
        while True:
            time.sleep(5)
            try:
                state, name, signal = cpe.uplink(self.config)
                after, now, cpu = self.counters(), time.monotonic(), cpu_times()
                rates = [round(8 * (b - a) / (now - at) / 1e6, 2) for a, b in zip(before, after)]
                used, total = cpu[0] - busy[0], cpu[1] - busy[1]
                memory = dict(re.findall(r"(\w+):\s+(\d+)", open("/proc/meminfo").read()))
                disk = shutil.disk_usage("/")
                self.data = {
                    "internet": {"state": state, "wifi": name, "signal": signal},
                    "traffic": {"down": rates[0], "up": rates[1]},
                    "pi": {"temp": round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000),
                           "cpu": round(100 * used / total) if total else 0,
                           "memory": round(100 - 100 * int(memory["MemAvailable"]) / int(memory["MemTotal"])),
                           "disk_free_gb": round(disk.free / 1e9, 1), "power": power()}}
                before, at, busy = after, now, cpu
            except (OSError, ValueError, KeyError) as error:
                print("measurement failed:", error, flush=True)


def cpu_times():
    values = [int(v) for v in open("/proc/stat").readline().split()[1:9]]
    return sum(values) - values[3] - values[4], sum(values)


def power():
    """Power trouble reported by the firmware: "low" now, "was_low" since boot, "hot", "ok" or "unknown"."""
    try:
        out = subprocess.run(["/usr/bin/vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=3).stdout
        flags = int(out.split("=")[1], 16)
    except (OSError, IndexError, ValueError, subprocess.TimeoutExpired):
        return "unknown"
    return "low" if flags & 1 else "hot" if flags & 0xC else "was_low" if flags & 0x10000 else "ok"


def monitor_state():
    try:
        return json.loads(cpe.STATE.read_text())
    except (OSError, ValueError):
        return None


class App:
    def __init__(self):
        self.config = cpe.load_config()
        self.devices, self.station = Devices(self.config), Station(self.config)
        self.host = socket.gethostname().split(".")[0]
        self.marked = 0.0
        self.mark_lock = threading.Lock()

    def drone(self, state, now):
        link = (state or {}).get("links", {}).get("drone", {})
        recent = window(link, 20, now)
        return link, recent, quality(link, recent)

    def status(self, viewer):
        state, now = monitor_state(), cpe.uptime()
        link, recent, drone = self.drone(state, now)
        level, title, advice = headline(state, drone, now)
        devices = self.devices.listing(time.monotonic(), viewer)
        home = self.config["targets"]["drone"]
        strays = [d["ip"] for d in devices if d["kind"] == "Raspberry Pi" and d["ip"] != home]
        if level == "idle" and strays:
            advice = f"A Raspberry Pi is connected at {strays[0]}. If it's the drone, set its address to {home}."
        tower = (state or {}).get("links", {}).get("cpe", {})
        seen = link.get("last_seen")
        return {"level": level, "title": title, "advice": advice,
                "drone": {"quality": drone, **recent, "ip": home,
                          "last_seen": duration(now - seen) if seen is not None else None,
                          "page": self.config.get("drone_page") or None},
                "cpe": {"up": bool(tower.get("up")), "cable": bool((state or {}).get("cable")),
                        "ip": self.config["targets"]["cpe"], **window(tower, 20, now)},
                "devices": devices, "events": events(), "marks": marks(),
                "station": self.station.data, "clock_ok": cpe.clock_ok(), "uptime": duration(now),
                "address": f"http://{self.host}.local"}

    def history(self, target, span):
        if target not in self.config["targets"]:
            return None
        if span == "day":
            return {"step": 600, "span": 86400, "points": day_history(target, datetime.now())}
        link = (monitor_state() or {}).get("links", {}).get(target, {})
        return {"step": 5, "span": 900, "points": live_history(link, cpe.uptime())}

    def mark(self, metres):
        """Save the drone link's last 20 seconds against a distance."""
        with self.mark_lock:
            if time.monotonic() - self.marked < 1:
                return False
            self.marked = time.monotonic()
            _, recent, _ = self.drone(monitor_state(), cpe.uptime())
            cpe.LOGS.mkdir(exist_ok=True)
            new = not MARKS.exists()
            with open(MARKS, "a", newline="") as f:
                out = csv.DictWriter(f, MARK_FIELDS)
                if new:
                    out.writeheader()
                out.writerow({"time": cpe.now(), "clock_ok": int(cpe.clock_ok()), "uptime_s": cpe.uptime(), "metres": metres,
                              "loss_pct": "" if recent["loss"] is None else recent["loss"],
                              "avg_ms": "" if recent["ms"] is None else recent["ms"]})
            return True


class Handler(BaseHTTPRequestHandler):
    app = None
    timeout = 15
    server_version, sys_version = "cpe510", ""

    def allowed_host(self):
        """Refuse other names, so a website can't point its own domain at this server."""
        host = self.headers.get("Host", "").rsplit(":", 1)[0].lower()
        if host in ("localhost", self.app.host.lower(), self.app.host.lower() + ".local"):
            return True
        try:
            return bool(ipaddress.ip_address(host))
        except ValueError:
            return False

    def reply(self, code, body, kind="application/json", extra=()):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), *extra):
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def note_visitor(self):
        ip = self.client_address[0]
        for mac, address in neighbours(self.app.config["interface"]).items():
            if address == ip:
                self.app.devices.seen(mac, ip, time.monotonic(), self.headers.get("User-Agent", ""))

    def do_GET(self):
        url = urlsplit(self.path)
        if not self.allowed_host():
            self.reply(403, {"error": "Open this page by its address."})
        elif url.path == "/":
            self.note_visitor()
            self.reply(200, (cpe.HOME / "dashboard.html").read_bytes(), "text/html; charset=utf-8", [(
                "Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                           "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'")])
        elif url.path == "/api/status":
            self.reply(200, self.app.status(self.client_address[0]))
        elif url.path == "/api/history":
            query = parse_qs(url.query)
            found = self.app.history(query.get("target", ["drone"])[0], query.get("span", ["live"])[0])
            self.reply(200 if found else 404, found or {"error": "Unknown link."})
        elif re.fullmatch(r"/logs/(link-\d{4}-\d\d-\d\d|range-tests)\.csv", url.path):
            path = cpe.LOGS / url.path[6:]
            if path.is_file():
                self.reply(200, path.read_bytes(), "text/csv; charset=utf-8",
                           [("Content-Disposition", f'attachment; filename="{path.name}"')])
            else:
                self.reply(404, {"error": "Nothing recorded yet."})
        else:
            self.reply(404, {"error": "Not found."})

    do_HEAD = do_GET

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        # The custom header keeps other websites from posting here through a visitor's browser.
        if not self.allowed_host() or self.headers.get("X-CPE") != "1" or not 0 < length <= 1000:
            self.close_connection = True
            return self.reply(403, {"error": "Refused."})
        try:
            data = json.loads(self.rfile.read(length))
            if self.path == "/api/name":
                ok = self.app.devices.rename(str(data["mac"]), data["name"])
            elif self.path == "/api/mark":
                metres = int(data["metres"])
                ok = 0 <= metres <= 20000 and self.app.mark(metres)
            else:
                return self.reply(404, {"error": "Not found."})
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {"error": "That couldn't be read."})
        self.reply(200 if ok else 400, {"ok": bool(ok)})

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, interface):
        self.interface = interface
        super().__init__(("0.0.0.0", PORT), Handler)

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.interface.encode())
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_name, self.server_port = self.interface, PORT


def main():
    app = Handler.app = App()
    # Only the CPE's cable and this Pi itself. The Wi-Fi the Pi has joined can't open the page.
    servers = [Server(app.config["interface"]), Server("lo")]
    for job in (app.devices.run, app.station.run, servers[1].serve_forever):
        threading.Thread(target=job, daemon=True).start()
    print(f"Dashboard on port {PORT}", flush=True)
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
