#!/usr/bin/env python3
"""roles/agent_host/files/hermes-config-guard: a file that parses is copied once, a broken one is put aside and replaced by
the newest copy that parses, and nothing held is an error. Everything happens in a temporary folder."""
import importlib.machinery
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parent.parent / "roles/agent_host/files/hermes-config-guard"
BROKEN = "model:\n{}\nkanban:\n  a: 1\n"


def load():
    loader = importlib.machinery.SourceFileLoader("hermes_config_guard", str(GUARD))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("hermes_config_guard", loader))
    loader.exec_module(module)
    return module


class Guard(unittest.TestCase):
    def setUp(self):
        self.g = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="guard-"))
        self.config, self.store = self.tmp / "home/config.yaml", self.tmp / "store"
        self.config.parent.mkdir()
        self.n = 0
        self.g.time.strftime = self.stamp

    def stamp(self, *_a):
        self.n += 1
        return f"20260101-{self.n:06d}"

    def run_guard(self):
        return self.g.guard(str(self.config), str(self.store))

    def copies(self, kind):
        return sorted(p.name for p in self.store.glob(f"config.yaml.{kind}.*"))

    def test_no_file_yet_is_fine_and_keeps_nothing(self):
        self.assertEqual(self.run_guard(), (0, "absent"))
        self.assertFalse(self.store.exists())

    def test_a_file_that_parses_is_copied_once_per_content_and_only_the_last_five_stay(self):
        self.config.write_text("a: 1\n")
        self.assertEqual((self.run_guard(), self.run_guard()), ((0, "ok"), (0, "ok")))
        self.assertEqual(len(self.copies("good")), 1)
        self.assertEqual(os.stat(self.store).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.store / self.copies("good")[0]).st_mode & 0o777, 0o600)
        for i in range(2, 9):
            self.config.write_text(f"a: {i}\n")
            self.run_guard()
        self.assertEqual(len(self.copies("good")), 5)
        self.assertEqual((self.store / self.copies("good")[-1]).read_text(), "a: 8\n")

    def test_a_broken_file_is_put_aside_and_replaced_by_the_newest_copy_with_its_mode(self):
        self.config.write_text("a: 1\n")
        self.run_guard()
        self.config.write_text("a: 2\n")
        self.run_guard()
        self.config.write_text(BROKEN)
        self.config.chmod(0o640)
        status, what = self.run_guard()
        self.assertEqual((status, what.split(" from ")[0]), (0, "restored"))
        self.assertEqual(self.config.read_text(), "a: 2\n")
        self.assertEqual(os.stat(self.config).st_mode & 0o777, 0o640)
        self.assertEqual((self.store / self.copies("broken")[0]).read_text(), BROKEN)
        self.assertEqual(self.run_guard(), (0, "ok"))

    def test_text_a_list_and_an_empty_file_are_broken(self):
        for bad in ("just text\n", "- a\n", ""):
            self.config.write_text(bad)
            self.assertEqual(self.run_guard()[0], 1, bad)

    def test_without_a_copy_of_its_own_it_takes_hermes_last_good_backup_that_parses(self):
        backups = self.config.parent / "backups/config"
        backups.mkdir(parents=True)
        (backups / "config.yaml.good.20260101-000001").write_text("a: old\n")
        (backups / "config.yaml.good.20260101-000002").write_text("a: new\n")
        (backups / "config.yaml.good.20260101-000003").write_text(BROKEN)
        self.config.write_text(BROKEN)
        self.assertEqual(self.run_guard()[0], 0)
        self.assertEqual(self.config.read_text(), "a: new\n")

    def test_nothing_that_parses_is_an_error_and_the_file_stays(self):
        self.config.write_text(BROKEN)
        self.assertEqual(self.run_guard(), (1, "broken, and no copy that parses"))
        self.assertEqual(self.config.read_text(), BROKEN)


if __name__ == "__main__":
    unittest.main()
