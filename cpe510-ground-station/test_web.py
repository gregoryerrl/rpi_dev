import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

import cpe
import web

CONFIG = {"interface": "eth0", "uplink": "wlan0", "targets": {"cpe": "192.168.0.254", "drone": "192.168.0.3"},
          "dhcp_pool": ["192.168.0.100", "192.168.0.199"], "keep_days": 60}


def link(up, pings, last_seen=None):
    return {"up": up, "recent": pings, "last_seen": last_seen}


def state(drone, tower=True, cable=True, at=1000):
    return {"uptime": at, "cable": cable, "links": {"cpe": link(tower, [[at, .3]], at), "drone": drone}}


class HeadlineTests(unittest.TestCase):
    def level(self, s, now=1000):
        drone = s["links"]["drone"]
        return web.headline(s, web.quality(drone, web.window(drone, 20, now)), now)[:2]

    def test_the_most_basic_problem_comes_first(self):
        steady, gone = link(True, [[999, 5.0], [1000, 6.0]], 1000), link(False, [[1000, None]], 900)
        self.assertEqual(self.level(state(steady)), ("good", "Everything is working"))
        self.assertEqual(self.level(state(link(False, [[1000, None]]))), ("idle", "Ready for the drone"))
        self.assertEqual(self.level(state(gone)), ("bad", "Drone link lost"))
        self.assertEqual(self.level(state(link(True, [[999, None], [1000, 6.0]], 1000))), ("warn", "The drone link is weak"))
        self.assertEqual(self.level(state(gone, tower=False)), ("bad", "The CPE510 isn't answering"))
        self.assertEqual(self.level(state(gone, tower=False, cable=False)), ("bad", "The CPE510 cable is unplugged"))
        self.assertEqual(self.level(state(steady), now=1100), ("bad", "The monitor has stopped"))
        self.assertEqual(web.headline(None, "absent", 5)[0], "bad")

    def test_history_groups_pings_and_keeps_outages(self):
        found = web.live_history(link(True, [[987, 10.0], [988, 30.0], [992, None], [993, None], [999, 5.0]]), 1000)
        self.assertEqual(found, [{"age": 10, "ms": 20.0, "loss": 0}, {"age": 5, "ms": None, "loss": 100}, {"age": 0, "ms": 5.0, "loss": 0}])


class FolderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        for target, name, value in ((cpe, "LOGS", home / "logs"), (web, "DEVICES", home / "devices.json"),
                                    (web, "MARKS", home / "logs/range-tests.csv"), (cpe, "STATE", home / "state.json"),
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
        cpe.STATE.write_text(json.dumps(state(link(True, [[1000, 8.0]], 1000))))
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

    def test_status_and_range_mark(self):
        self.assertEqual(self.ask("/api/mark", {"metres": 300}, X_CPE="1")[0], 200)
        found = json.loads(self.ask("/api/status")[1])
        self.assertEqual((found["title"], found["marks"][0]["metres"], found["marks"][0]["avg_ms"]), ("Everything is working", "300", "8.0"))
        self.assertIn(b"300", self.ask("/logs/range-tests.csv")[1])

    def test_points_out_a_pi_at_another_address(self):
        cpe.STATE.write_text(json.dumps(state(link(False, [[1000, None]]))))
        web.Handler.app.devices.seen("88:a2:9e:00:00:01", "192.168.0.104", web.time.monotonic())
        self.assertIn("192.168.0.104", json.loads(self.ask("/api/status")[1])["advice"])

    def test_refuses_other_sites_bad_input_and_other_files(self):
        self.assertEqual(self.ask("/api/mark", {"metres": 300})[0], 403)
        self.assertEqual(self.ask("/api/mark", {"metres": -1}, X_CPE="1")[0], 400)
        self.assertEqual(self.ask("/api/mark", {"metres": "far"}, X_CPE="1")[0], 400)
        self.assertEqual(self.ask("/api/status", Host="evil.example")[0], 403)
        for path in ("/logs/../config.json", "/logs/events.log", "/config.json", "/api/history?target=other"):
            self.assertEqual(self.ask(path)[0], 404, path)


if __name__ == "__main__":
    unittest.main()
