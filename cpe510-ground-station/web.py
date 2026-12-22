#!/usr/bin/python3
"""Serve the CPE510 and ground Pi dashboard to devices on the CPE510 network. Settings go through admin.py."""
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
MARK_FIELDS = ["time", "clock_ok", "uptime_s", "device", "metres", "loss_pct", "avg_ms"]
ADMIN = "/run/cpe510-admin.sock"
MAX_WATCHED = 4
WEAK_SIGNAL = -70  # dBm
ONLINE_FOR = 60  # seconds a device stays listed after its last answer. Phones sleep.
PI_PREFIXES = ("2c:cf:67", "d8:3a:dd", "88:a2:9e", "dc:a6:32", "e4:5f:01", "28:cd:c1", "b8:27:eb", "98:fe:54")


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


def headline(state, net, count, now):
    """The one thing the user should know, and what to do about it."""
    if state is None or now - state["uptime"] > 15:
        return "bad", "The monitor has stopped", "On the Pi, run: systemctl --user restart cpe510"
    if not state["cable"]:
        return "bad", "The CPE510 cable is unplugged", "Connect the injector's LAN port to the Pi."
    if not state["links"].get("cpe", {}).get("up"):
        return "bad", "The CPE510 isn't answering", "Check that its power light is on. It needs about two minutes to start."
    kind, wifi = (net or {}).get("state"), (net or {}).get("wifi")
    if kind == "no_wifi":
        return "warn", "No internet", "The Pi isn't on a Wi-Fi. Choose one under Internet Wi-Fi. Devices here can still reach each other."
    if kind == "no_internet" and (net.get("signal") or 0) <= WEAK_SIGNAL:
        return "warn", "No internet", f"The Pi's signal from {wifi} is weak. Move the Pi closer to that router or choose another Wi-Fi."
    if kind == "no_internet":
        return "warn", "No internet", f"The Pi is on {wifi}, but that Wi-Fi has no internet. Check it or choose another one."
    if kind == "conflict":
        return "warn", "This Wi-Fi can't be shared", f"{wifi} uses the same addresses as the CPE510. Choose another Wi-Fi."
    devices = "1 device is" if count == 1 else f"{count or 'No'} devices are"
    if kind == "off":
        return "idle", "Internet sharing is off", f"The CPE510 is working. {devices} connected."
    return "good", "Everything is working", f"{devices} connected" + (f", with internet from {wifi}." if kind == "shared" else ".")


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
            found.append({"time": match[1], "clock_ok": not match[2], "text": match[3]})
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
                                | {"192.168.0.%d" % n for n in range(2, 21)})
        self.addresses = [a for a in self.addresses if a != config["cpe"]]

    def save(self):
        temp = DEVICES.with_suffix(".tmp")
        temp.write_text(json.dumps(self.known, indent=1))
        temp.replace(DEVICES)
        # The monitor pings these.
        temp.write_text(json.dumps({mac: {"ip": d["watch"], "name": self.title(mac)}
                                    for mac, d in self.known.items() if d.get("watch")}))
        temp.replace(cpe.WATCHED)

    def title(self, mac):
        known = self.known.get(mac, {})
        return known.get("name") or known.get("kind") or "Unnamed device"

    def seen(self, mac, ip, at, agent=""):
        if ip == self.config["cpe"]:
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
            if self.known.get(mac, {}).get("watch", ip) != ip:
                self.known[mac]["watch"] = ip
                self.save()
            if not entry["online"]:
                entry["online"] = True
                joined = f"{self.title(mac)} joined ({ip})"
        if joined and not self.quiet:
            cpe.event(joined)

    def expire(self, at):
        left = []
        with self.lock:
            for mac, entry in self.live.items():
                if entry["online"] and at - entry["seen"] > ONLINE_FOR:
                    entry["online"] = False
                    left.append(f"{self.title(mac)} left ({entry['ip']})")
        for text in left:
            cpe.event(text)

    def rename(self, mac, name):
        with self.lock:
            if mac not in self.known:
                return False
            self.known[mac]["name"] = clean_name(name)
            self.save()
            return True

    def watch(self, mac, on):
        """Start or stop graphing a device. "watch" holds its latest address."""
        with self.lock:
            if mac not in self.known or on and (mac not in self.live
                                                or sum(1 for d in self.known.values() if d.get("watch")) >= MAX_WATCHED):
                return False
            self.known[mac].pop("watch", None)
            if on:
                self.known[mac]["watch"] = self.live[mac]["ip"]
            self.save()
            return True

    def who(self, ip):
        """Name a visitor for the event log."""
        with self.lock:
            return next((f"{self.title(mac)} ({ip})" for mac, e in self.live.items() if e["ip"] == ip), ip)

    def listing(self, at, viewer):
        with self.lock:
            return sorted(({"mac": mac, "ip": e["ip"], "name": self.title(mac), "you": e["ip"] == viewer,
                            "kind": self.known.get(mac, {}).get("kind", ""), "watched": bool(self.known.get(mac, {}).get("watch"))}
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
        self.address = ""

    def counters(self):
        base = f"/sys/class/net/{self.config['interface']}/statistics/"
        return [int(open(base + n).read()) for n in ("tx_bytes", "rx_bytes")]

    def run(self):
        before, at, busy = self.counters(), time.monotonic(), cpu_times()
        while True:
            time.sleep(5)
            try:
                state, name, signal = cpe.uplink(self.config)
                self.address = next((str(n.ip) for n in addresses(self.config["interface"])), "")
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


def addresses(interface):
    out = subprocess.run(["/usr/sbin/ip", "-j", "-4", "addr", "show", "dev", interface], capture_output=True, text=True).stdout
    return [ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}") for r in json.loads(out or "[]") for a in r.get("addr_info", [])]


def monitor_state():
    try:
        return json.loads(cpe.STATE.read_text())
    except (OSError, ValueError):
        return None


def admin(**request):
    """Ask the root helper for one of its few actions. Passwords pass through here and are never written down."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(40)
            sock.connect(ADMIN)
            sock.sendall(json.dumps(request).encode() + b"\n")
            with sock.makefile("rb") as f:
                return json.loads(f.readline(1 << 18))
    except (OSError, ValueError):
        return {"ok": False, "text": "Settings aren't available right now."}


def wifi_name(code):
    try:
        return clean_name(bytes.fromhex(code).decode(errors="replace")) or "a Wi-Fi"
    except (TypeError, ValueError):
        return "a Wi-Fi"


class App:
    def __init__(self):
        self.config = cpe.load_config()
        self.devices, self.station = Devices(self.config), Station(self.config)
        self.host = socket.gethostname().split(".")[0]
        self.marked = 0.0
        self.mark_lock = threading.Lock()

    def links(self, state, now):
        """The CPE510, the internet and each watched device, with their last 20 seconds."""
        found = []
        for key, (ip, _, name) in cpe.targets(self.config).items():
            link = (state or {}).get("links", {}).get(key, {})
            recent, seen = window(link, 20, now), link.get("last_seen")
            found.append({"id": key, "name": name, "ip": ip, "quality": quality(link, recent), **recent,
                          "last_seen": duration(now - seen) if seen is not None else None})
        return found

    def status(self, viewer):
        state, now = monitor_state(), cpe.uptime()
        devices, net = self.devices.listing(time.monotonic(), viewer), self.station.data.get("internet")
        level, title, advice = headline(state, net, len(devices), now)
        return {"level": level, "title": title, "advice": advice, "links": self.links(state, now),
                "cpe": {"up": bool((state or {}).get("links", {}).get("cpe", {}).get("up")),
                        "cable": bool((state or {}).get("cable")), "ip": self.config["cpe"]},
                "devices": devices, "events": events(), "marks": marks(), "station": self.station.data,
                "clock_ok": cpe.clock_ok(), "uptime": duration(now), "host": self.host, "address": self.station.address}

    def history(self, target, span):
        if target not in cpe.targets(self.config):
            return None
        if span == "day":
            return {"step": 600, "span": 86400, "points": day_history(target, datetime.now())}
        link = (monitor_state() or {}).get("links", {}).get(target, {})
        # The internet is pinged every third second.
        step = 15 if target == "internet" else 5
        return {"step": step, "span": 900, "points": bucket(
            ((cpe.uptime() - at, 1, ms is not None, ms or 0) for at, ms in link.get("recent", [])), 900, step)}

    def change(self, path, data, viewer):
        """Carry out a settings request and note who asked, since there's no login."""
        who, pin = self.devices.who(viewer), data.get("pin", "")
        if path == "/api/wifi/join":
            reply = admin(do="join", id=data["id"], password=data.get("password", ""), hidden=data.get("hidden") is True, pin=pin)
            text = f"{who} asked to switch the internet Wi-Fi to {wifi_name(data['id'])}"
            if reply["ok"]:
                threading.Thread(target=self.follow, daemon=True).start()
        elif path == "/api/wifi/forget":
            reply, text = admin(do="forget", id=data["id"], pin=pin), f"{who} removed the saved Wi-Fi {wifi_name(data['id'])}"
        elif path == "/api/sharing":
            on = data["on"] is True
            reply, text = admin(do="sharing", on=on, pin=pin), f"{who} turned internet sharing {'on' if on else 'off'}"
        elif path == "/api/power" and data["do"] in ("restart", "shutdown"):
            reply = admin(do=data["do"], pin=pin)
            text = f"{who} " + ("restarted this Pi" if data["do"] == "restart" else "shut down this Pi")
        else:
            return None
        if reply["ok"]:
            cpe.event(text)
        elif reply.get("pin") and pin:
            cpe.event(f"{who} entered a wrong PIN")
        return reply

    @staticmethod
    def follow():
        """Log how a Wi-Fi change ended."""
        for _ in range(90):
            time.sleep(2)
            job = admin(do="job").get("job")
            if job and not job["busy"]:
                return cpe.event(job["text"])

    def mark(self, target, metres):
        """Save a watched device's last 20 seconds against a distance."""
        link = next((l for l in self.links(monitor_state(), cpe.uptime()) if l["id"] == target), None)
        if link is None or target in ("cpe", "internet"):
            return False
        with self.mark_lock:
            if time.monotonic() - self.marked < 1:
                return False
            self.marked = time.monotonic()
            cpe.LOGS.mkdir(exist_ok=True)
            new = not MARKS.exists()
            with open(MARKS, "a", newline="") as f:
                out = csv.DictWriter(f, MARK_FIELDS)
                if new:
                    out.writeheader()
                out.writerow({"time": cpe.now(), "clock_ok": int(cpe.clock_ok()), "uptime_s": cpe.uptime(),
                              "device": link["name"].lstrip("=+-@"), "metres": metres,
                              "loss_pct": "" if link["loss"] is None else link["loss"],
                              "avg_ms": "" if link["ms"] is None else link["ms"]})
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
            found = self.app.history(query.get("target", ["cpe"])[0], query.get("span", ["live"])[0])
            self.reply(200 if found else 404, found or {"error": "Unknown link."})
        elif url.path == "/api/wifi":
            found = admin(do="list", rescan=url.query == "scan")
            self.reply(200 if found["ok"] else 503, found)
        elif url.path == "/api/job":
            found = admin(do="job")
            self.reply(200 if found["ok"] else 503, found)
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
                ok = 0 <= metres <= 20000 and self.app.mark(str(data["target"]), metres)
            elif self.path == "/api/watch":
                ok = self.app.devices.watch(str(data["mac"]), data["on"] is True)
            else:
                found = self.app.change(self.path, data, self.client_address[0])
                return self.reply(404 if found is None else 200 if found["ok"] else 409, found or {"error": "Not found."})
        except (ValueError, KeyError, TypeError, AttributeError):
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
