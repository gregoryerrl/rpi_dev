import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import wifi_menu as wifi


# Run the actual detached shell jobs against a simulated radio. SSH disappearing
# must leave either the requested connection or the previous one active.
FAKE_NM = """#!/bin/sh
echo "$*" >> "$RUNTIME_DIRECTORY/calls"
case " $* " in
    *" GENERAL.CON-UUID "*) echo old-uuid ;;
    *" connection up uuid target "*) exit "${JOIN_STATUS:-0}" ;;
esac
"""


class HandoffTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)
        for name, script in (("nmcli", FAKE_NM), ("sleep", "#!/bin/sh\nexit 0\n")):
            path = self.folder / name
            path.write_text(script)
            path.chmod(0o755)

    def run_job(self, script, *args, **env):
        return subprocess.run(["/bin/sh", "-c", script, "pi-wifi", *args],
                              env={**os.environ, "PATH": f"{self.folder}:/usr/bin:/bin",
                                   "RUNTIME_DIRECTORY": str(self.folder), **env},
                              capture_output=True, text=True)

    def calls(self):
        return (self.folder / "calls").read_text()

    def test_new_profile_saved_after_join(self):
        result = self.run_job(wifi.HANDOFF, "target", "yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertLess(calls.index("connection up uuid target"), calls.index("connection modify uuid target"))
        self.assertNotIn("connection delete", calls)

    def test_wrong_password_restores_previous_and_discards_only_new_profile(self):
        for fresh in ("yes", "no"):
            with self.subTest(fresh=fresh):
                result = self.run_job(wifi.HANDOFF, "target", fresh, JOIN_STATUS="4")
                self.assertNotEqual(result.returncode, 0)
                calls = self.calls()
                self.assertTrue(calls.rstrip().endswith("connection up uuid old-uuid ifname wlan0"))
                self.assertEqual("connection delete uuid target" in calls, fresh == "yes")
                self.assertNotIn("connection modify", calls)
                (self.folder / "calls").unlink()


class MenuTests(unittest.TestCase):
    @patch("wifi_menu.subprocess.run")
    def test_menu_lists_saved_and_nearby_networks_without_access_points(self, run):
        radio = wifi.Radio.__new__(wifi.Radio)
        radio.device = "/wifi"
        radio.settings = MagicMock()
        radio.settings.ListConnections.return_value = ["/ap", "/saved"]
        props = {wifi.NM + ".Device": {"ActiveConnection": "/active"},
                 wifi.NM + ".Connection.Active": {"Id": "Office profile", "Uuid": "office"}}
        radio.properties = lambda path, name: props[name]

        def profile(path, unused):
            con, ssid, mode = (({"id": "Shared", "uuid": "ap"}, b"Shared", "ap") if path == "/ap"
                               else ({"id": "Office profile", "uuid": "office"}, b"Office Wi-Fi", "infrastructure"))
            obj = MagicMock()
            obj.GetSettings.return_value = {"connection": con, wifi.WIFI: {"ssid": ssid, "mode": mode}}
            return obj
        radio.interface = profile
        run.return_value = subprocess.CompletedProcess([], 0, stdout="546573743A57:73:(none):psk:WPA2\n")
        rows, active, current = radio.overview()
        self.assertEqual((active, current), ("office", "Office profile"))
        self.assertEqual([(n.name, n.signal) for n in rows], [("Office Wi-Fi", None), ("Test:W", 73)])

    def test_hex_ssids_security_and_deduplication(self):
        text = ("413A5C:32:(none):psk:WPA2\n413A5C:71:(none):psk:WPA2\n"
                "42:38:(none):802.1X:WPA2 802.1X\n43:34:(none):(none):\n"
                "44:77:(none):sae:WPA3\n:50:(none):psk:WPA2\n")
        self.assertEqual(wifi.scan_rows(text), {(b"A:\\", "wpa-psk"): 71, (b"B", "other"): 38,
                                               (b"C", "open"): 34, (b"D", "sae"): 77})
        self.assertNotIn("\x1b", wifi.Network(b"untrusted\x1b[2J", "open").name)

    @patch("wifi_menu.start_job", side_effect=subprocess.CalledProcessError(1, "systemd-run"))
    @patch("wifi_menu.getpass.getpass", return_value="example-test-pass")
    @patch("sys.stdin.isatty", return_value=True)
    def test_busy_unit_cleans_staged_profile_and_keeps_psk_out_of_job(self, isatty, password, start):
        radio = MagicMock()
        with self.assertRaises(subprocess.CalledProcessError):
            wifi.create_and_switch(radio, b"Sample", "wpa-psk", True)
        profile = radio.settings.AddConnectionUnsaved.call_args.args[0]
        self.assertEqual(bytes(profile[wifi.WIFI]["ssid"]), b"Sample")
        self.assertTrue(profile[wifi.WIFI]["hidden"])
        self.assertFalse(profile["connection"]["autoconnect"])
        self.assertEqual(profile[wifi.SEC]["psk"], "example-test-pass")
        start.assert_called_once_with(wifi.HANDOFF, profile["connection"]["uuid"], "yes")
        radio.interface.return_value.Delete.assert_called_once()

    @patch("wifi_menu.start_job")
    @patch("builtins.print")
    def test_same_network_and_declining_never_start_job(self, output, start):
        known = wifi.Network(b"Home", "wpa-psk", "saved-profile", "home-uuid")
        self.assertFalse(wifi.switch(known, "home-uuid"))
        with patch("builtins.input", return_value=""):
            self.assertFalse(wifi.switch(known, "old-uuid"))
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
