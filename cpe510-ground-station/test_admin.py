from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import admin

CAFE, HOME = b"Cafe", b"Home"
SCAN = "\n".join([f"{HOME.hex()}:80:pair_ccmp psk:pair_ccmp psk:WPA1 WPA2:AA:00:00:00:00:01", f"{CAFE.hex()}:40:(none):pair_ccmp psk:WPA2:AA:00:00:00:00:02",
                  f"{CAFE.hex()}:60:(none):pair_ccmp psk sae:WPA2 WPA3:AA:00:00:00:00:03", f"{b'Tower'.hex()}:99:(none):pair_ccmp psk:WPA2:CC:00:00:00:00:01",
                  f"{b'Office'.hex()}:50:(none):pair_ccmp 802.1X:WPA2 802.1X:AA:00:00:00:00:04", ":70::::AA:00:00:00:00:05", "junk"])


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.now, self.calls, self.broken = "home", [], set()
        self.error = "Error: Secrets were required, but not provided."
        self.settings = mock.Mock()
        self.profiles = [{"uuid": "home", "ssid": HOME, "used": 5, "removable": False}]
        for name, value in (("nm", self.nm), ("active", lambda: self.now), ("saved", lambda: self.profiles), ("cpe_mac", lambda: "cc:00:00:00:00:01"),
                            ("interface", lambda *a: self.settings), ("ranges", lambda device: []), ("JOB", admin.Job()), ("PINS", admin.PinLock()), ("PIN", Path("/nonexistent/pin"))):
            patch = mock.patch.object(admin, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def nm(self, *args, timeout=0):
        self.calls.append(args)
        code, error = 0, ""
        if "up" in args:
            target = args[args.index("uuid") + 1]
            if target in self.broken or "new" in self.broken and target != "home":
                code, error, self.now = 4, self.error, ""
            else:
                self.now = target
        return subprocess.CompletedProcess(args, code, SCAN if "list" in args else "", error)

    def test_lists_each_network_once_without_the_cpe(self):
        found = {n["name"]: n for n in admin.wifi_list()}
        self.assertEqual(sorted(found), ["Cafe", "Home", "Office"])
        self.assertEqual((found["Cafe"]["signal"], found["Home"]["current"], found["Home"]["removable"], found["Office"]["security"]), (60, True, False, "other"))

    def test_joins_a_new_network(self):
        self.assertEqual(admin.change(CAFE, "good-password", False, "wpa-psk", []), (True, "Connected to Cafe."))
        self.assertEqual(self.settings.AddConnectionUnsaved.call_args.args[0][admin.SECURITY], {"key-mgmt": "wpa-psk", "psk": "good-password"})
        self.assertNotIn("good-password", str(self.calls))
        self.assertIn("connection.autoconnect", self.calls[-1])

    def test_a_wrong_password_goes_back_and_keeps_nothing(self):
        self.broken = {"new"}
        ok, text = admin.change(CAFE, "wrong-password", False, "wpa-psk", [])
        self.assertEqual((ok, text, self.now), (False, "Couldn't use Cafe: the password looks wrong. Back on the previous Wi-Fi.", "home"))
        self.assertEqual([c[1] for c in self.calls if c[0] == "connection"], ["delete"])

    def test_a_visible_network_is_not_called_out_of_range(self):
        self.broken, self.error = {"new"}, "Error: The Wi-Fi network could not be found"
        self.assertIn("password may be wrong", admin.change(CAFE, "wrong-password", False, "wpa-psk", [])[1])
        self.assertIn("out of range", admin.change(b"Far", "wrong-password", True, "wpa-psk", [])[1])

    def test_a_wrong_new_password_keeps_the_saved_one(self):
        self.profiles.append({"uuid": "cafe", "ssid": CAFE, "used": 1, "removable": True})
        self.broken = {"new"}
        self.assertFalse(admin.change(CAFE, "wrong-password", False, "wpa-psk", self.profiles[1:])[0])
        self.assertNotIn(("connection", "delete", "uuid", "cafe"), self.calls)

    def test_refuses_a_network_that_clashes_with_the_cpe(self):
        with mock.patch.object(admin, "ranges", lambda device: [admin.ipaddress.ip_network("192.168.0.0/24")]):
            ok, text = admin.change(CAFE, "good-password", False, "wpa-psk", [])
        self.assertEqual((ok, self.now), (False, "home"))
        self.assertIn("same addresses", text)

    def test_pin_guards_changes_and_pauses_guessing(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(admin, "PIN", Path(folder) / "pin"), \
                mock.patch.object(admin, "systemctl") as systemctl, mock.patch.object(admin, "print", create=True):
            with mock.patch.object(admin.sys, "stdin", **{"isatty.return_value": False, "readline.return_value": "2468\n"}):
                admin.set_pin()
            self.assertNotIn("2468", admin.PIN.read_text().split())
            self.assertEqual(admin.PIN.stat().st_mode & 0o777, 0o600)
            off = {"do": "sharing", "on": False}
            for request in (off, {**off, "pin": 2468}, {"do": "join", "id": CAFE.hex(), "password": "good-password"}, {"do": "forget", "id": CAFE.hex()}, {"do": "shutdown"}):
                with self.assertRaises(admin.PinNeeded):
                    admin.handle(request)
            systemctl.assert_not_called()
            self.assertIn("networks", admin.handle({"do": "list"}))
            admin.handle({**off, "pin": "2468"})
            systemctl.assert_called_once()
            for _ in range(admin.PIN_TRIES):
                with self.assertRaises(admin.PinNeeded):
                    admin.handle({**off, "pin": "1111"})
            with self.assertRaisesRegex(admin.Refused, "Too many"):
                admin.handle({**off, "pin": "2468"})
            admin.PINS.until = 0
            admin.handle({**off, "pin": "2468"})
            admin.PIN.write_text("damaged")
            with self.assertRaises(ValueError):
                admin.handle({**off, "pin": "2468"})

    def test_refuses_bad_requests(self):
        for request in ({"do": "join", "id": CAFE.hex()}, {"do": "join", "id": CAFE.hex(), "password": "short"}, {"do": "join", "id": b"Tower".hex(), "password": "12345678"},
                        {"do": "join", "id": b"Office".hex(), "password": "12345678"}, {"do": "join", "id": "zz"}, {"do": "join", "id": "00" * 33, "password": "12345678"},
                        {"do": "join", "id": CAFE.hex(), "password": "line\nbreak"}, {"do": "forget", "id": HOME.hex()}, {"do": "forget", "id": CAFE.hex()}, {"do": "run"}, {}):
            with self.assertRaises(admin.Refused, msg=str(request)):
                admin.handle(request)
        self.assertFalse(admin.JOB.state["busy"])


if __name__ == "__main__":
    unittest.main()
