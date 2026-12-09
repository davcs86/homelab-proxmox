#!/usr/bin/env python3
"""The DB heartbeat files roles/db_host writes for examples/instance-home equal, byte for byte and mode for mode, the files
today's installer rendered for the same values (fixtures: homelab-edge fd2741b, tools/pve-setup.py db_heartbeat_files);
and the full stage stops before any change when the inventory lacks the heartbeat's values. Needs the platform checked out beside this repository."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import child_env  # noqa: E402

ROLE = ROOT / "roles/db_host"
TASKS = ROLE / "tasks/heartbeat.yml"
FIXTURES = ROOT / "scripts/tests/fixtures/db-heartbeat"
INVENTORY = ROOT / "examples/instance-home/inventory/hosts.yml"
# What the play knows only at run time: the host's tailnet address and the decrypted token (a fake one here).
RUNTIME = {"db_tailnet_ipv4": "100.64.0.20", "edge_secrets": {"gatus_heartbeat_db_token": "example-db-heartbeat-token"}}
HEARTBEAT_VARS = ("db_heartbeat_endpoint", "db_heartbeat_seconds")
GUARD_MSG = "the inventory lacks db_heartbeat_endpoint or db_heartbeat_seconds"
REACHED = "past the heartbeat guard"
ITEM = re.compile(r"\{\{\s*item\.(\w+)\s*\}\}")


def files():
    """(src, dest, mode, no_log) of every template task in heartbeat.yml, loops unrolled."""
    out = []
    for task in yaml.safe_load(TASKS.read_text()):
        args = task.get("ansible.builtin.template")
        if not args:
            continue
        for item in task.get("loop") or [{}]:
            field = {k: ITEM.sub(lambda m, i=item: str(i[m[1]]), str(v)) for k, v in args.items()}
            out.append((field["src"], field["dest"], field["mode"], task.get("no_log") is True))
    return out


def render(extra):
    """Renders each template task's file under a temporary root as the example's host `db`; returns {dest: (bytes, mode)}."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d, "root")
        items = []
        for src, dest, mode, _ in files():
            Path(root, dest.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
            items.append({"src": src, "dest": str(root) + dest, "mode": mode})
        # A role with db_host's defaults and templates, so each variable keeps the precedence it has in db_host.
        probe = Path(d, "roles/probe")
        (probe / "tasks").mkdir(parents=True)
        for part in ("defaults", "templates"):
            (probe / part).symlink_to(ROLE / part)
        (probe / "tasks/main.yml").write_text(yaml.safe_dump([{"ansible.builtin.template": {
            "src": "{{ item.src }}", "dest": "{{ item.dest }}", "mode": "{{ item.mode }}"}, "loop": items}]))
        play = [{"hosts": "db", "connection": "local", "gather_facts": False, "roles": ["probe"]}]
        Path(d, "play.yml").write_text(yaml.safe_dump(play))
        Path(d, "extra.json").write_text(json.dumps({**RUNTIME, **extra}))
        r = subprocess.run(["ansible-playbook", "-i", str(INVENTORY), "play.yml", "-e", "@extra.json"], cwd=d,
                           env=child_env({"ANSIBLE_ROLES_PATH": str(Path(d, "roles"))}), capture_output=True, text=True, check=False)
        if r.returncode:
            raise AssertionError(r.stdout[-3000:] + r.stderr[-2000:])
        return {dest: (Path(root, dest.lstrip("/")).read_bytes(), f"{Path(root, dest.lstrip('/')).stat().st_mode & 0o7777:04o}")
                for _, dest, _, _ in files()}


def run_role(stage, drop=()):
    """Runs db_host for the example's host `db` at `stage`, with tailnet_host (the role's first task after the guard) a stub
    that fails, and with the inventory lines setting `drop` removed. Returns (exit code, output)."""
    with tempfile.TemporaryDirectory() as d:
        inventory = Path(d, "inventory")
        shutil.copytree(INVENTORY.parent, inventory)
        group_vars = inventory / "group_vars/all/main.yml"
        lines = group_vars.read_text().splitlines(keepends=True)
        kept = [line for line in lines if line.split(":")[0] not in drop]
        assert len(lines) - len(kept) == len(drop), "each dropped variable is one inventory line"
        group_vars.write_text("".join(kept))
        roles = Path(d, "roles")
        (roles / "tailnet_host/tasks").mkdir(parents=True)
        (roles / "tailnet_host/tasks/main.yml").write_text(yaml.safe_dump([{"ansible.builtin.fail": {"msg": REACHED}}]))
        (roles / "db_host").symlink_to(ROLE)
        play = [{"hosts": "db", "connection": "local", "gather_facts": False, "vars": {"db_stage": stage}, "roles": ["db_host"]}]
        Path(d, "play.yml").write_text(yaml.safe_dump(play))
        r = subprocess.run(["ansible-playbook", "-i", str(inventory / "hosts.yml"), "play.yml"], cwd=d,
                           env=child_env({"ANSIBLE_ROLES_PATH": str(roles)}), capture_output=True, text=True, check=False)
        return r.returncode, r.stdout + r.stderr


def fixture(case):
    modes = dict(line.split()[::-1] for line in (FIXTURES / case / "MODES").read_text().splitlines())
    return {dest: ((FIXTURES / case / dest.lstrip("/")).read_bytes(), mode) for dest, mode in modes.items()}


class Files(unittest.TestCase):
    def test_the_role_runs_the_heartbeat_tasks(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
        self.assertIn("heartbeat.yml", [t.get("ansible.builtin.import_tasks") for t in main])

    def test_the_example_renders_todays_files(self):
        self.assertEqual(render({}), fixture("example"))

    def test_without_an_edge_address_the_curl_file_has_no_resolve_line(self):
        (dest, want), = fixture("no-edge-ip").items()
        self.assertEqual(render({"db_heartbeat_edge_ip": ""})[dest], want)

    def test_only_the_token_file_is_secret_and_it_is_never_logged(self):
        self.assertEqual([dest for _, dest, _, no_log in files() if no_log], ["/etc/db-heartbeat.curl"])


class Guard(unittest.TestCase):
    def test_without_the_heartbeat_values_the_full_stage_fails_before_any_change(self):
        for missing in [HEARTBEAT_VARS, HEARTBEAT_VARS[:1], HEARTBEAT_VARS[1:]]:
            with self.subTest(missing=missing):
                code, out = run_role("full", missing)
                self.assertNotEqual(code, 0, out[-2000:])
                self.assertIn(GUARD_MSG, out)
                self.assertNotIn(REACHED, out)

    def test_with_them_the_guard_passes(self):
        code, out = run_role("full")
        self.assertNotEqual(code, 0, out[-2000:])
        self.assertIn(REACHED, out)
        self.assertNotIn(GUARD_MSG, out)

    def test_the_bootstrap_stage_does_not_need_them(self):
        code, out = run_role("bootstrap", HEARTBEAT_VARS)
        self.assertIn(REACHED, out)
        self.assertNotIn(GUARD_MSG, out)


if __name__ == "__main__":
    unittest.main()
