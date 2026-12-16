#!/usr/bin/env python3
"""Terraform destroys a guest only when its entry says state: down: the real bpg/proxmox provider plans, offline
(-refresh=false), against a written state. Guests set down are the plan's only deletes and summary.py's gate admits them;
a protected guest whose entry left the site file fails the plan (prevent_destroy).
Run from terraform/ after `terraform init` (it reuses .terraform/providers); needs no API and no network."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE = HERE.parent / "terraform"
PROVIDER = 'provider["registry.terraform.io/bpg/proxmox"]'
LXC, VM = "proxmox_virtual_environment_container", "proxmox_virtual_environment_vm"
# A dummy in the token's format: the provider is configured but never called.
ENV = dict(os.environ, PROXMOX_VE_API_TOKEN="terraform@pve!homelab=00000000-0000-0000-0000-000000000000", TF_IN_AUTOMATION="1")


def instance(rtype, block, key, vmid):
    attributes = {"id": str(vmid), "node_name": "pve", "vm_id": vmid, "tags": []}
    if rtype == VM:
        attributes["name"] = key
    return {"mode": "managed", "type": rtype, "name": block, "provider": PROVIDER,
            "instances": [{"index_key": key, "schema_version": 0, "attributes": attributes}]}


def plan(fixture, in_state, resources):
    """(exit code, output, the planned resource changes) of the module on a state holding `resources`."""
    with tempfile.TemporaryDirectory() as d:
        work = Path(d)
        for f in [*MODULE.glob("*.tf"), MODULE / ".terraform.lock.hcl"]:
            shutil.copy(f, work / f.name)
        shutil.copytree(MODULE / "tests/fixtures", work / "tests/fixtures")
        shutil.copytree(MODULE / ".terraform/providers", work / ".terraform/providers")
        (work / "state.json").write_text(json.dumps({
            "version": 4, "terraform_version": "1.17.2", "serial": 1, "lineage": "00000000-0000-0000-0000-000000000000",
            "outputs": {}, "resources": resources}))

        def tf(*args):
            return subprocess.run(["terraform", *args, "-no-color"], cwd=work, env=ENV, capture_output=True, text=True)

        r = tf("init", "-input=false", f"-backend-config=path={work / 'state.json'}")
        if r.returncode:
            raise AssertionError(f"terraform init: {r.stdout[-3000:]}{r.stderr[-3000:]}")
        r = tf("plan", "-refresh=false", "-lock=false", "-input=false", "-out=plan.bin", f"-var=site_file=tests/fixtures/{fixture}",
               f"-var=in_state={json.dumps(in_state)}")
        if r.returncode:
            return r.returncode, r.stdout + r.stderr, []
        shown = json.loads(tf("show", "-json", "plan.bin").stdout)
        (work / "plan.json").write_text(json.dumps(shown))
        gates = {site: subprocess.run([sys.executable, str(HERE / "summary.py"), "gate", str(work / "plan.json"), "--site",
                                       str(work / "tests/fixtures" / site)], capture_output=True, text=True)
                 for site in ("updown.yml", "updown-down.yml")}
        return 0, gates, shown["resource_changes"]


class GuestDestroy(unittest.TestCase):
    def test_guests_set_down_are_the_plans_only_deletes_and_the_gate_admits_them(self):
        rc, gates, changes = plan("updown-down.yml", ["prod", "tmp"],
                                  [instance(VM, "disposable", "prod", 130), instance(LXC, "disposable", "tmp", 131)])
        self.assertEqual(rc, 0, gates)
        self.assertEqual(sorted((c["address"], tuple(c["change"]["actions"])) for c in changes if c["change"]["actions"] != ["no-op"]),
                         [(f'{LXC}.disposable["tmp"]', ("delete",)), (f'{VM}.disposable["prod"]', ("delete",))])
        admitted = gates["updown-down.yml"]
        self.assertEqual((admitted.returncode, sorted(admitted.stdout.split("\n"))), (0, ["", "destroy prod", "destroy tmp"]), admitted.stderr)
        refused = gates["updown.yml"]  # the same plan against a site file that sets them up
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("state: down", refused.stderr)

    def test_protected_block_keeps_prevent_destroy(self):
        rc, out, _ = plan("deleted.yml", ["app", "db"], [instance(VM, "guest", "app", 111), instance(LXC, "guest", "db", 101)])
        self.assertNotEqual(rc, 0, "the plan destroys a protected guest")
        self.assertIn("Instance cannot be destroyed", out)
        self.assertIn(f'{VM}.guest["app"]', out)

    def test_a_protected_guest_given_state_down_is_not_destroyed(self):
        """web was created without state; state: down on it is no route to its destroy."""
        rc, out, _ = plan("updown-web-down.yml", ["web"], [instance(VM, "guest", "web", 121)])
        self.assertNotEqual(rc, 0, "the plan destroys a protected guest")
        self.assertIn("Instance cannot be destroyed", out)
        self.assertIn(f'{VM}.guest["web"]', out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
