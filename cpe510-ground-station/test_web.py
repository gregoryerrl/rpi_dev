import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

import cpe
import web

CONFIG = cpe.DEFAULTS
MAC = "aa:aa:aa:aa:aa:aa"
SHARED = {"state": "shared", "wifi": "Home", "signal": -50}


def link(up, pings, last_seen=None):
    return {"up": up, "recent": pings, "last_seen": last_seen}


def state(tower=True, cable=True, at=1000, **links):
    return {"uptime": at, "cable": cable, "links": {"cpe": link(tower, [[at, .3]], at), **links}}


class HeadlineTests(unittest.TestCase):
    def test_the_most_basic_problem_comes_first(self):
        def level(s, net=SHARED, now=1000):
            return web.headline(s, net, 2, now)[:2]
        lost = {"state": "no_wifi", "wifi": None}
        self.assertEqual(level(state()), ("good", "Everything is working"))
        self.assertEqual(level(state(), lost), ("warn", "No internet"))
        for signal, advice in ((-50, "has no internet"), (-72, "signal from Home is weak"), (None, "has no internet")):
            self.assertIn(advice, web.headline(state(), {"state": "no_internet", "wifi": "Home", "signal": signal}, 2, 1000)[2])
        self.assertEqual(level(state(), {"state": "conflict", "wifi": "x"}), ("warn", "This Wi-Fi can't be shared"))
        self.assertEqual(level(state(), {"state": "off", "wifi": "x"}), ("idle", "Internet sharing is off"))
        self.assertEqual(level(state(tower=False), lost), ("bad", "The CPE510 isn't answering"))
        self.assertEqual(level(state(tower=False, cable=False)), ("bad", "The CPE510 cable is unplugged"))
        self.assertEqual(level(state(), now=1100), ("bad", "The monitor has stopped"))
        self.assertEqual(level(None), ("bad", "The monitor has stopped"))

    def test_link_quality(self):
        for expected, found in (("good", link(True, [[999, 5.0], [1000, 6.0]], 1000)), ("weak", link(True, [[999, None], [1000, 6.0]], 1000)),
                                ("lost", link(False, [[1000, None]], 900)), ("absent", link(False, [[1000, None]])), ("unknown", {})):
            self.assertEqual(web.quality(found, web.window(found, 20, 1000)), expected)


class FolderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        for target, name, value in ((cpe, "LOGS", home / "logs"), (web, "DEVICES", home / "devices.json"),
                                    (web, "MARKS", home / "logs/range-tests.csv"), (cpe, "STATE", home / "state.json"),
                                    (cpe, "WATCHED", home / "watched.json"), (web, "ADMIN", str(home / "admin.sock")),
                                    (cpe, "load_config", lambda: CONFIG)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)


class DeviceTests(FolderTests):
    def test_join_rename_and_leave(self):
        with mock.patch.object(cpe, "event") as event:
            devices = web.Devices(CONFIG)
            devices.quiet = False
            devices.seen("aa:aa:aa:aa:aa:aa", "192.168.0.100", 0)
            devices.seen("aa:aa:aa:aa:aa:aa", "192.168.0.100", 5, "Mozilla/5.0 (Linux; Android 16)")
            devices.seen("ee:ee:ee:ee:ee:ee", "192.168.0.254", 5)
            self.assertEqual([d["name"] for d in devices.listing(5, "192.168.0.100")], ["Android device"])
            self.assertTrue(devices.rename("aa:aa:aa:aa:aa:aa", "  Field\nphone "))
            self.assertFalse(devices.rename("bb:bb:bb:bb:bb:bb", "x"))
            devices.expire(50)
            self.assertEqual(len(devices.listing(50, "")), 1)
            devices.expire(66)
            self.assertEqual(devices.listing(66, ""), [])
        self.assertEqual([c.args[0] for c in event.call_args_list],
                         ["Unnamed device joined (192.168.0.100)", "Field phone left (192.168.0.100)"])
        self.assertEqual(web.Devices(CONFIG).known["aa:aa:aa:aa:aa:aa"], {"kind": "Android device", "name": "Field phone"})


class ServerTests(FolderTests):
    def setUp(self):
        super().setUp()
        cpe.STATE.write_text(json.dumps(state(**{MAC: link(True, [[1000, 8.0]], 1000)})))
        for name, value in (("uptime", lambda: 1000),):
            patch = mock.patch.object(cpe, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        web.Handler.app = web.App()
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def ask(self, path, data=None, **headers):
        request = urllib.request.Request(self.url + path, data and json.dumps(data).encode(),
                                         {k.replace("_", "-"): v for k, v in headers.items()})
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def test_watch_graph_and_range_mark(self):
        devices = web.Handler.app.devices
        devices.seen(MAC, "192.168.0.100", web.time.monotonic())
        self.assertEqual(self.ask("/api/history?target=" + MAC)[0], 404)
        self.assertEqual(self.ask("/api/mark", {"target": MAC, "metres": 300}, X_CPE="1")[0], 400)
        self.assertEqual(self.ask("/api/watch", {"mac": MAC, "on": True}, X_CPE="1")[0], 200)
        devices.seen(MAC, "192.168.0.107", web.time.monotonic())  # DHCP gave it another address
        self.assertEqual(cpe.targets(CONFIG)[MAC], ("192.168.0.107", "eth0", "Unnamed device"))
        self.assertEqual(json.loads(self.ask("/api/history?target=" + MAC)[1])["points"], [{"age": 0, "ms": 8.0, "loss": 0}])
        self.assertEqual(self.ask("/api/mark", {"target": MAC, "metres": 300}, X_CPE="1")[0], 200)
        found = json.loads(self.ask("/api/status")[1])
        self.assertEqual((found["marks"][0]["metres"], found["marks"][0]["avg_ms"], found["links"][2]["quality"]), ("300", "8.0", "good"))
        self.assertIn(b"300", self.ask("/logs/range-tests.csv")[1])
        self.assertEqual(self.ask("/api/watch", {"mac": MAC, "on": False}, X_CPE="1")[0], 200)
        self.assertNotIn(MAC, cpe.targets(CONFIG))

    def helper(self, reply):
        """Stand in for admin.py and collect what it's asked."""
        asked = []
        server = socket.socket(socket.AF_UNIX)
        server.bind(web.ADMIN)
        server.listen()
        self.addCleanup(server.close)

        def run():
            while True:
                try:
                    connection = server.accept()[0]
                except OSError:
                    return
                with connection, connection.makefile("rb") as f:
                    asked.append(json.loads(f.readline()))
                    connection.sendall(json.dumps(reply).encode() + b"\n")
        threading.Thread(target=run, daemon=True).start()
        return asked

    def test_settings_reach_the_helper_and_the_password_is_never_logged(self):
        asked = self.helper({"ok": True, "job": {"busy": False, "text": "Connected to Cafe."}})
        with mock.patch.object(web.time, "sleep"), mock.patch.object(cpe, "event") as event:
            self.assertEqual(self.ask("/api/wifi/join", {"id": b"Cafe".hex(), "password": "secret-pass", "pin": "2468"}, X_CPE="1")[0], 200)
            for _ in range(200):
                if event.call_count == 2:
                    break
                threading.Event().wait(.01)
        self.assertEqual(asked[0], {"do": "join", "id": b"Cafe".hex(), "password": "secret-pass", "hidden": False, "pin": "2468"})
        self.assertEqual([c.args[0] for c in event.call_args_list],
                         ["127.0.0.1 asked to switch the internet Wi-Fi to Cafe", "Connected to Cafe."])

    def test_a_wrong_pin_is_logged_without_the_pin(self):
        self.helper({"ok": False, "pin": True, "text": "That PIN is wrong."})
        with mock.patch.object(cpe, "event") as event:
            self.assertTrue(json.loads(self.ask("/api/sharing", {"on": False}, X_CPE="1")[1])["pin"])
            event.assert_not_called()
            self.ask("/api/sharing", {"on": False, "pin": "1111"}, X_CPE="1")
        event.assert_called_once_with("127.0.0.1 entered a wrong PIN")

    def test_a_refusal_is_shown(self):
        self.helper({"ok": False, "text": "Enter the Wi-Fi password."})
        code, body = self.ask("/api/wifi/join", {"id": "41"}, X_CPE="1")
        self.assertEqual((code, json.loads(body)["text"]), (409, "Enter the Wi-Fi password."))

    def test_refuses_other_sites_bad_input_and_other_files(self):
        asked = self.helper({"ok": True})
        for path, data in (("/api/mark", {"target": MAC, "metres": 300}), ("/api/power", {"do": "shutdown"}), ("/api/sharing", {"on": False})):
            self.assertEqual(self.ask(path, data)[0], 403, path)
            self.assertEqual(self.ask(path, data, X_CPE="1", Host="evil.example")[0], 403, path)
        for path, data in (("/api/power", {"do": "format"}), ("/api/other", {})):
            self.assertEqual(self.ask(path, data or {"x": 1}, X_CPE="1")[0], 404, path)
        self.assertEqual(self.ask("/api/wifi/join", {}, X_CPE="1")[0], 403)
        self.assertEqual(self.ask("/api/wifi/join", ["x"], X_CPE="1")[0], 400)
        self.assertEqual(asked, [])
        self.assertEqual(self.ask("/api/mark", {"target": "cpe", "metres": 5}, X_CPE="1")[0], 400)
        self.assertEqual(self.ask("/api/status", Host="evil.example")[0], 403)
        for path in ("/logs/../config.json", "/logs/events.log", "/config.json", "/api/history?target=other"):
            self.assertEqual(self.ask(path)[0], 404, path)


if __name__ == "__main__":
    unittest.main()
