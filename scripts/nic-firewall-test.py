#!/usr/bin/env python3
"""Adopting a guest whose NIC has firewall = true plans no firewall change: the real bpg/proxmox provider plans, offline
(-refresh=false), against a state holding both fixture guests with that flag set. A control copy without the firewall
entries in ignore_changes must plan the flag to false, so the harness is shown to see the change.
Run from terraform/ after `terraform init` (it reuses .terraform/providers); needs no API and no network."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parent.parent / "terraform"
FIXTURE = "tests/fixtures/nic-firewall.yml"
PROVIDER = 'provider["registry.terraform.io/bpg/proxmox"]'
# A dummy in the token's format: the provider is configured but never called.
ENV = dict(os.environ, PROXMOX_VE_API_TOKEN="terraform@pve!homelab=00000000-0000-0000-0000-000000000000", TF_IN_AUTOMATION="1")


def instance(rtype, key, attributes):
    return {"mode": "managed", "type": rtype, "name": "guest", "provider": PROVIDER,
            "instances": [{"index_key": key, "schema_version": 0, "attributes": attributes}]}


STATE = {"version": 4, "terraform_version": "1.17.2", "serial": 1, "lineage": "00000000-0000-0000-0000-000000000000", "outputs": {},
         "resources": [
             instance("proxmox_virtual_environment_container", "db", {
                 "id": "101", "node_name": "pve", "vm_id": 101, "tags": [], "unprivileged": True,
                 "cpu": [{"architecture": "amd64", "cores": 2, "limit": 0, "units": 1024}],
                 "memory": [{"dedicated": 4096, "swap": 512}],
                 "disk": [{"datastore_id": "local-zfs", "size": 32, "acl": False, "quota": False, "replicate": True,
                           "mount_options": [], "path_in_datastore": "subvol-101-disk-0"}],
                 "network_interface": [{"name": "eth0", "bridge": "vmbr0", "firewall": True, "enabled": True,
                                        "mac_address": "02:00:00:00:00:02", "mtu": 0, "rate_limit": 0, "vlan_id": 0}]}),
             instance("proxmox_virtual_environment_vm", "app", {
                 "id": "111", "node_name": "pve", "vm_id": 111, "name": "app", "tags": [],
                 "cpu": [{"cores": 4}], "memory": [{"dedicated": 8192}],
                 "disk": [{"datastore_id": "local-zfs", "size": 80, "interface": "scsi0"}],
                 "network_device": [{"bridge": "vmbr0", "firewall": True, "model": "virtio", "enabled": True,
                                     "mac_address": "02:00:00:00:00:01", "mtu": 0, "queues": 0, "rate_limit": 0,
                                     "vlan_id": 0, "trunks": "", "disconnected": False}]}),
         ]}
NICS = {"proxmox_virtual_environment_container": "network_interface", "proxmox_virtual_environment_vm": "network_device"}


def tf(cwd, *args):
    r = subprocess.run(["terraform", *args, "-no-color"], cwd=cwd, env=ENV, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"terraform {args[0]}: {r.stdout[-3000:]}{r.stderr[-3000:]}")
    return r.stdout


def plan(strip_ignore=False):
    """The planned resource changes of the module (or of a copy without the firewall ignores) on STATE."""
    with tempfile.TemporaryDirectory() as d:
        work = Path(d)
        for f in [*MODULE.glob("*.tf"), MODULE / ".terraform.lock.hcl"]:
            text = f.read_text()
            if strip_ignore:
                text = re.sub(r"\s*network_(?:device|interface)\[\d+\]\.firewall,", "", text)
            (work / f.name).write_text(text)
        shutil.copytree(MODULE / "tests/fixtures", work / "tests/fixtures")
        shutil.copytree(MODULE / ".terraform/providers", work / ".terraform/providers")
        (work / "state.json").write_text(json.dumps(STATE))
        tf(work, "init", "-input=false", f"-backend-config=path={work / 'state.json'}")
        tf(work, "plan", "-refresh=false", "-lock=false", "-input=false", "-out=plan.bin",
           f"-var=site_file={FIXTURE}", '-var=in_state=["app","db"]')
        return json.loads(tf(work, "show", "-json", "plan.bin"))["resource_changes"]


def firewall_flags(changes):
    """(type, key) -> (flags before, flags after) of each guest's NICs, and the actions."""
    out = {}
    for rc in changes:
        nic = NICS.get(rc["type"])
        if nic:
            ch = rc["change"]
            out[(rc["type"], rc["index"])] = ([n.get("firewall") for n in (ch["before"] or {}).get(nic) or []],
                                              [n.get("firewall") for n in (ch["after"] or {}).get(nic) or []], ch["actions"])
    return out


class NicFirewall(unittest.TestCase):
    def test_adopted_nic_firewall_is_left_alone(self):
        flags = firewall_flags(plan())
        self.assertEqual(len(flags), 2, flags)
        for key, (before, after, actions) in flags.items():
            with self.subTest(key):
                self.assertIn(actions, (["update"], ["no-op"]), key)
                self.assertEqual(before, [True])
                self.assertEqual(after, [True])

    def test_control_without_the_ignore_plans_the_change(self):
        flags = firewall_flags(plan(strip_ignore=True))
        for key, (before, after, actions) in flags.items():
            with self.subTest(key):
                self.assertEqual(actions, ["update"], key)
                self.assertEqual((before, after), ([True], [False]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
