import csv
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import cpe


class LinkTests(unittest.TestCase):
    def test_drop_needs_three_misses_and_recovers_on_first_reply(self):
        link = cpe.Link()
        self.assertEqual([link.add(m) for m in (1.0, None, None, 2.0, None, None, None, None, 3.0)],
                         ["up", None, None, None, None, None, "down", None, "up"])

    def test_absent_target_never_reports_a_drop(self):
        link = cpe.Link()
        self.assertEqual({link.add(None) for _ in range(10)}, {None})
        self.assertIs(link.up, False)

    def test_summary(self):
        link = cpe.Link()
        for ms in (1.0, 3.0, None, None):
            link.add(ms)
        self.assertEqual(link.summary(), {"sent": 4, "received": 2, "loss_pct": 50.0, "avg_ms": 2.0, "max_ms": 3.0})


class InternetTests(unittest.TestCase):
    def test_wifi_with_the_same_range_as_the_cpe_is_reported(self):
        same, other = (cpe.ipaddress.ip_network(n) for n in ("192.168.0.0/24", "10.1.2.0/24"))
        config = {"interface": "eth0", "uplink": "wlan0"}
        for wifi, blocked in ((same, True), (other, False)):
            with mock.patch.object(cpe, "networks", lambda i: [wifi if i == "wlan0" else same]), \
                 mock.patch.object(cpe, "ping", return_value=5.0), \
                 mock.patch.object(cpe.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="SSID: x")):
                self.assertEqual("BLOCKED" in cpe.internet(config), blocked)


class LogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.logs = Path(temp.name)
        patch = mock.patch.object(cpe, "LOGS", self.logs)
        patch.start()
        self.addCleanup(patch.stop)

    def test_absent_drone_is_skipped_but_cpe_outage_is_logged(self):
        links = {"cpe": cpe.Link(), "drone": cpe.Link()}
        for link in links.values():
            for _ in range(5):
                link.add(None)
        cpe.write_minute(links, 60)
        rows = list(csv.DictReader(next(self.logs.glob("link-*.csv")).read_text().splitlines()))
        self.assertEqual([(r["target"], r["loss_pct"]) for r in rows], [("cpe", "100.0")])
        self.assertEqual(links["cpe"].sent, 0)

    def test_only_old_daily_files_are_removed(self):
        for day in range(1, 6):
            (self.logs / f"link-2020-01-0{day}.csv").touch()
        (self.logs / "events.log").touch()
        cpe.write_minute({"cpe": cpe.Link()}, 3)
        names = sorted(p.name for p in self.logs.iterdir())
        self.assertEqual(names[:3], ["events.log", "link-2020-01-04.csv", "link-2020-01-05.csv"])
        self.assertEqual(len(names), 4)


if __name__ == "__main__":
    unittest.main()
