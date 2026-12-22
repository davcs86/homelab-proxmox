#!/usr/bin/env python3
"""backup-quiet.py: exit 0 outside the edge's push window (15 minutes before to 45 minutes after each time of
backup_schedule), 1 inside it, across midnight; 1 (fail closed) on any schedule but `*-*-* H[,H…]:MM:SS UTC` or a bad time."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/backup-quiet.py"
EXAMPLE = "*-*-* 00,12:00:00 UTC"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False)


class BackupQuiet(unittest.TestCase):
    def assertQuiet(self, schedule, at, rc):
        r = run(schedule, at)
        self.assertEqual(r.returncode, rc, f"{schedule} at {at}: {r.stdout}{r.stderr}")
        if rc:
            self.assertIn("push window", r.stderr)

    def test_the_window_around_each_hour(self):
        for at, rc in (("2026-12-22T23:44:00Z", 0), ("2026-12-22T23:45:00Z", 1), ("2026-12-23T00:00:00Z", 1),
                       ("2026-12-23T00:44:00Z", 1), ("2026-12-23T00:44:59Z", 1), ("2026-12-23T00:45:00Z", 0),
                       ("2026-12-22T11:44:59Z", 0), ("2026-12-22T11:45:00Z", 1), ("2026-12-22T12:10:00Z", 1),
                       ("2026-12-22T12:45:00Z", 0), ("2026-12-22T06:00:00Z", 0)):
            with self.subTest(at=at):
                self.assertQuiet(EXAMPLE, at, rc)

    def test_it_wraps_across_midnight(self):
        for schedule, at, rc in (("*-*-* 23:30:00 UTC", "2026-12-23T00:14:59Z", 1), ("*-*-* 23:30:00 UTC", "2026-12-23T00:15:00Z", 0),
                                 ("*-*-* 23:30:00 UTC", "2026-12-22T23:14:59Z", 0), ("*-*-* 23:30:00 UTC", "2026-12-22T23:15:00Z", 1),
                                 ("*-*-* 00:10:00 UTC", "2026-12-22T23:55:00Z", 1), ("*-*-* 00:10:00 UTC", "2026-12-22T23:54:59Z", 0),
                                 ("*-*-* 0:10:00 UTC", "2026-12-31T23:55:00Z", 1)):
            with self.subTest(schedule=schedule, at=at):
                self.assertQuiet(schedule, at, rc)

    def test_the_time_is_taken_in_utc(self):
        self.assertQuiet(EXAMPLE, "2026-12-23T01:30:00+01:00", 1)
        self.assertQuiet(EXAMPLE, "2026-12-23T01:30:00+00:00", 0)

    def test_it_fails_closed_on_anything_else(self):
        for schedule in ("garbage", "daily", "", "*-*-* 00,12:00:00", "*-*-* 00,12:00:00 Europe/Berlin", "*-*-* 24:00:00 UTC",
                         "*-*-* 00:60:00 UTC", "*-*-* 00,12:00 UTC", "Mon *-*-* 00:00:00 UTC", "*-*-* 00,,12:00:00 UTC",
                         "*-*-* 00/2:00:00 UTC", "*-*-* 00,12:00:00 UTC\n"):
            with self.subTest(schedule=schedule):
                r = run(schedule, "2026-12-22T06:00:00Z")
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("backup-quiet:", r.stderr)
        for at in ("now", "2026-13-01T00:00:00Z", ""):
            with self.subTest(at=at):
                self.assertEqual(run(EXAMPLE, at).returncode, 1)
        self.assertNotEqual(run().returncode, 0)
        self.assertNotEqual(run(EXAMPLE, "2026-12-22T06:00:00Z", "extra").returncode, 0)

    def test_without_a_time_it_uses_the_clock(self):
        r = run(EXAMPLE)
        self.assertIn(r.returncode, (0, 1), r.stderr)
        self.assertIn("push window", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
