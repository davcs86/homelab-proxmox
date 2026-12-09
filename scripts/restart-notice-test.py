#!/usr/bin/env python3
"""restart-notice.py on `terraform show -json` plans: every guest updated in place is listed with its changed attributes,
marked `restarts` where bpg/proxmox restarts a running guest for that change; nothing for a plan with no update; it never
fails. Its rules are tied to the provider version terraform/versions.tf and pins.yml pin."""
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/restart-notice.py"
LXC = "proxmox_virtual_environment_container"
VM = "proxmox_virtual_environment_vm"


def change(rtype, key, before, after, actions=("update",), after_unknown=None):
    return {"address": f'{rtype}.guest["{key}"]', "mode": "managed", "type": rtype, "name": "guest", "index": key,
            "change": {"actions": list(actions), "before": before, "after": after, "after_unknown": after_unknown or {}}}


def lxc(vmid, memory=1024, mp_size="8G"):
    return {"vm_id": vmid, "memory": [{"dedicated": memory, "swap": 0}], "tags": [],
            "mount_point": [{"path": "/data", "volume": "local-zfs:subvol-101-disk-1", "size": mp_size}]}


def vm(vmid, memory=2048, hotplug=None, disk_size=20, cores=2):
    return {"vm_id": vmid, "hotplug": hotplug, "cpu": [{"cores": cores, "hotplugged": 0, "type": "host"}],
            "memory": [{"dedicated": memory, "floating": 0, "shared": 0, "hugepages": "", "keep_hugepages": False}],
            "disk": [{"interface": "scsi0", "datastore_id": "local-zfs", "size": disk_size, "aio": "", "queues": 0}]}


def run(changes, raw=None):
    with tempfile.TemporaryDirectory() as d:
        plan = Path(d, "plan.json")
        plan.write_text(raw if raw is not None else json.dumps({"format_version": "1.2", "resource_changes": changes}))
        return subprocess.run([sys.executable, str(SCRIPT), str(plan)], capture_output=True, text=True)


def line(out, guest):
    found = [ln for ln in out.splitlines() if f"`{guest}`" in ln]
    assert len(found) == 1, f"one line for {guest}: {out!r}"
    return found[0]


class RestartNotice(unittest.TestCase):
    def test_mount_point_size_change_restarts(self):
        r = run([change(LXC, "db", lxc(101), lxc(101, mp_size="16G"))])
        self.assertEqual(r.returncode, 0, r.stderr)
        db = line(r.stdout, "db")
        self.assertIn("`mount_point`", db)
        self.assertIn("restarts", db)

    def test_nested_unknown_counts_as_changed(self):
        r = run([change(LXC, "db", lxc(101), lxc(101), after_unknown={"mount_point": [{"volume": True}], "tags": []})])
        db = line(r.stdout, "db")
        self.assertIn("`mount_point`", db)
        self.assertNotIn("`tags`", db)
        self.assertIn("restarts", db)

    def test_memory_increase_listed_unmarked(self):
        hp = "network,disk,usb,memory"
        r = run([change(VM, "app", vm(111, hotplug=hp), vm(111, memory=4096, hotplug=hp))])
        self.assertEqual(r.returncode, 0, r.stderr)
        app = line(r.stdout, "app")
        self.assertIn("`memory`", app)
        self.assertNotIn("restarts", app)

    def test_vm_memory_without_memory_hotplug_restarts(self):
        r = run([change(VM, "app", vm(111), vm(111, memory=4096))])
        self.assertIn("restarts", line(r.stdout, "app"))

    def test_vm_memory_decrease_restarts_even_with_hotplug(self):
        hp = "network,disk,usb,memory"
        r = run([change(VM, "app", vm(111, memory=4096, hotplug=hp), vm(111, memory=2048, hotplug=hp))])
        self.assertIn("restarts", line(r.stdout, "app"))

    def test_lxc_memory_change_restarts(self):
        r = run([change(LXC, "db", lxc(101), lxc(101, memory=2048))])
        self.assertIn("restarts", line(r.stdout, "db"))

    def test_vm_cpu_cores_restart(self):
        r = run([change(VM, "app", vm(111), vm(111, cores=4))])
        self.assertIn("`cpu`", line(r.stdout, "app"))
        self.assertIn("restarts", line(r.stdout, "app"))

    def test_vm_disk_grow_with_disk_hotplug_unmarked(self):
        r = run([change(VM, "app", vm(111), vm(111, disk_size=40))])
        self.assertIn("`disk`", line(r.stdout, "app"))
        self.assertNotIn("restarts", line(r.stdout, "app"))

    def test_vm_disk_grow_without_disk_hotplug_restarts(self):
        r = run([change(VM, "app", vm(111, hotplug="network,usb"), vm(111, hotplug="network,usb", disk_size=40))])
        self.assertIn("restarts", line(r.stdout, "app"))

    def test_vm_machine_restarts(self):
        before, after = vm(111), vm(111)
        before["machine"], after["machine"] = "pc", "q35"
        r = run([change(VM, "app", before, after)])
        self.assertIn("restarts", line(r.stdout, "app"))

    def test_lxc_tags_unmarked(self):
        after = lxc(101)
        after["tags"] = ["db"]
        r = run([change(LXC, "db", lxc(101), after)])
        self.assertIn("`tags`", line(r.stdout, "db"))
        self.assertNotIn("restarts", line(r.stdout, "db"))

    def test_no_update_writes_nothing(self):
        r = run([change(VM, "app", None, vm(111), actions=("create",)),
                 change(LXC, "db", lxc(101), lxc(101), actions=("no-op",))])
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_values_never_printed(self):
        before, after = vm(111), vm(111)
        before["description"], after["description"] = "old-value-xyz", "new-value-xyz"
        r = run([change(VM, "app", before, after)])
        self.assertIn("`description`", r.stdout)
        self.assertNotIn("value-xyz", r.stdout + r.stderr)

    def test_unreadable_plan_never_fails(self):
        r = run([], raw="{not json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("restart notice unavailable", r.stdout)

    def test_rules_follow_the_pinned_provider(self):
        src = SCRIPT.read_text()
        rules = re.search(r'^PROVIDER_VERSION = "([^"]+)"$', src, re.M)
        tf = re.search(r'source\s*=\s*"bpg/proxmox"\s*\n\s*version\s*=\s*"([^"]+)"', (ROOT / "terraform/versions.tf").read_text())
        pins = yaml.safe_load((ROOT / "playbooks/group_vars/all/pins.yml").read_text())
        self.assertTrue(rules and tf, "PROVIDER_VERSION or the versions.tf pin is missing")
        self.assertEqual({rules[1], tf[1], pins["terraform_bpg_proxmox_version"]}, {tf[1]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
