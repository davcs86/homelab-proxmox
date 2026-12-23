#!/usr/bin/env python3
"""summary.py: the adoption and target gates on a plan's JSON, the guests whose host key is still to pin, and the job
summary (plan and apply results, guests waiting for add-guest, retired, pending a restart, host keys to pin), never a
setting's value."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
SUMMARY = HERE / "summary.py"
SITE = HERE.parent / "examples/instance-home/nodes/example.yml"
LXC, VM = "proxmox_virtual_environment_container", "proxmox_virtual_environment_vm"
# The example instance's throwaway key (no private half), without its comment.
KEY = " ".join(yaml.safe_load(SITE.read_text())["ssh_public_key"].split()[:2])


def change(name, actions, importing=False, kind=LXC, block="guest"):
    c = {"actions": actions, "before": {}, "after": {}}
    if importing:
        c["importing"] = {"id": f"pve/{name}"}
    return {"address": f'{kind}.{block}["{name}"]', "type": kind, "name": block, "index": name, "change": c}


def plan(*changes, waiting=()):
    return {"resource_changes": list(changes), "planned_values": {"outputs": {"waiting": {"value": list(waiting)}}}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        inv = self.d / "inventory"
        inv.mkdir()
        (inv / "hosts.yml").write_text("all:\n  children:\n    database:\n      hosts:\n        db: {}\n    apps:\n      hosts:\n"
                                       "        app-staging: {}\n        app: {}\n")
        (inv / "known_hosts").write_text(f"# pinned\napp {KEY}\n")
        (inv / "known_hosts_guests").write_text(f"app-staging {KEY}\n")
        self.inv = inv

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, value):
        p = self.d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value if isinstance(value, str) else json.dumps(value))
        return str(p)

    def run_summary(self, *args):
        return subprocess.run([sys.executable, str(SUMMARY), *args], capture_output=True, text=True, check=False)

    def render(self, *args):
        r = self.run_summary("render", "--title", "proxmox-apply plan: example", "--site", str(SITE), "--inventory", str(self.inv), *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout


class Gate(Base):
    def gate(self, p, *args):
        return self.run_summary("gate", self.write("plan.json", p), *args)

    def test_adoption_gate_rejects_1_to_change(self):
        r = self.gate(plan(change("db", ["no-op"], True), change("app", ["update"], True, VM)))
        self.assertEqual(r.returncode, 1)
        self.assertIn('guest["app"]', r.stderr)
        self.assertIn("update", r.stderr)

    def test_adoption_gate_rejects_another_change_beside_an_import(self):
        r = self.gate(plan(change("db", ["no-op"], True), change("app", ["update"], kind=VM)))
        self.assertEqual(r.returncode, 1)
        self.assertIn('guest["app"]', r.stderr)

    def test_imports_only_pass_and_name_the_imported_guests(self):
        r = self.gate(plan(change("db", ["no-op"], True), change("app", ["no-op"], True, VM), change("app-staging", ["no-op"], kind=VM)))
        self.assertEqual((r.returncode, r.stdout), (0, "import db\nimport app\n"), r.stderr)

    def test_a_plan_without_imports_is_not_gated(self):
        r = self.gate(plan(change("db", ["update"])))
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_target_creates_only_that_guest(self):
        self.assertEqual(self.gate(plan(change("new", ["create"]), change("db", ["no-op"])), "--target", "new").returncode, 0)
        self.assertEqual(self.gate(plan(change("new", ["no-op"])), "--target", "new").returncode, 0)  # already created: resume
        for bad in (plan(change("new", ["create"]), change("db", ["update"])), plan(change("new", ["update"])),
                    plan(change("other", ["create"])), plan(), plan(change("new", ["create"]), change("db", ["no-op"], True))):
            with self.subTest(bad=bad):
                r = self.gate(bad, "--target", "new")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertTrue(r.stderr)

    def site_with(self, *more):
        site = yaml.safe_load(SITE.read_text())
        site["guests"] += list(more)
        return self.write("site.yml", yaml.safe_dump(site))

    def test_a_destroy_of_a_down_guest_is_admitted(self):
        site = self.site_with({"name": "prod", "kind": "vm", "vmid": 130, "state": "down"})
        r = self.gate(plan(change("prod", ["delete"], kind=VM, block="disposable"), change("db", ["update"])), "--site", site)
        self.assertEqual((r.returncode, r.stdout), (0, "destroy prod\n"), r.stderr)

    def test_any_other_destroy_fails(self):
        site = self.site_with({"name": "prod", "kind": "vm", "vmid": 130, "state": "down"},
                              {"name": "live", "kind": "vm", "vmid": 131, "state": "up"})
        gone = change("prod", ["delete"], kind=VM, block="disposable")
        other_type = {"address": 'terraform_data.disposable["prod"]', "type": "terraform_data", "name": "disposable", "index": "prod",
                      "change": {"actions": ["delete"]}}
        cases = {"a protected address": (plan(change("prod", ["delete"], kind=VM)), ["--site", site]),
                 "a protected guest of the site": (plan(change("db", ["delete"])), ["--site", site]),
                 "a guest set up": (plan(change("live", ["delete"], kind=VM, block="disposable")), ["--site", site]),
                 "a replace": (plan(change("prod", ["delete", "create"], kind=VM, block="disposable")), ["--site", site]),
                 "a replace, created first": (plan(change("prod", ["create", "delete"], kind=VM, block="disposable")), ["--site", site]),
                 "a guest the site file does not hold": (plan(change("ghost", ["delete"], kind=VM, block="disposable")), ["--site", site]),
                 "another resource type": (plan(other_type), ["--site", site]),
                 "no site file": (plan(gone), []),
                 "beside an import": (plan(change("db", ["no-op"], True), gone), ["--site", site]),
                 "under a target": (plan(change("new", ["create"]), gone), ["--site", site, "--target", "new"])}
        for name, (p, args) in cases.items():
            with self.subTest(name):
                r = self.gate(p, *args)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertNotIn("destroy ", r.stdout)
                self.assertTrue(r.stderr)
        r = self.gate(plan(change("live", ["delete"], kind=VM, block="disposable")), "--site", site)
        self.assertIn("state: down", r.stderr)

    def test_an_unreadable_plan_fails(self):
        r = self.run_summary("gate", self.write("bad.json", "{"))
        self.assertNotEqual(r.returncode, 0)


class Where(Base):
    """where: the host that holds a guest, by the name the addresses and SSH use; Proxmox reports its node's own name."""
    def where(self, site, node, names=("db",)):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "site.yml").write_text(yaml.safe_dump(site))
            Path(d, "resources.json").write_text(json.dumps([{"vmid": 100, "node": node, "type": "lxc"}]))
            Path(d, "addresses.json").write_text(json.dumps({"pve": "100.64.0.1", "pve-a": "100.64.0.2"}))
            return subprocess.run([sys.executable, str(SUMMARY), "where", "--site", str(Path(d, "site.yml")), "--resources",
                                   str(Path(d, "resources.json")), "--addresses", str(Path(d, "addresses.json")), *names],
                                  capture_output=True, text=True, check=False)

    GUESTS = [{"name": "db", "kind": "lxc", "vmid": 100}]

    def test_a_standalone_sites_node_name_differs_from_its_host(self):
        r = self.where({"kind": "standalone", "host": "pve", "node": "pve01", "guests": self.GUESTS}, "pve01")
        self.assertEqual((r.returncode, r.stdout), (0, "db lxc 100 pve 100.64.0.1\n"), r.stderr)

    def test_a_standalone_site_without_node_is_named_as_its_host(self):
        r = self.where({"kind": "standalone", "host": "pve", "guests": self.GUESTS}, "pve")
        self.assertEqual((r.returncode, r.stdout), (0, "db lxc 100 pve 100.64.0.1\n"), r.stderr)

    def test_a_cluster_member_is_its_node(self):
        r = self.where({"kind": "cluster", "members": [{"name": "pve-a"}, {"name": "pve-b"}], "guests": self.GUESTS}, "pve-a")
        self.assertEqual((r.returncode, r.stdout), (0, "db lxc 100 pve-a 100.64.0.2\n"), r.stderr)

    def test_a_node_that_is_no_host_of_the_site_stops_it(self):
        for site in ({"kind": "standalone", "host": "pve", "node": "pve01", "guests": self.GUESTS},
                     {"kind": "cluster", "members": [{"name": "pve-a"}], "guests": self.GUESTS}):
            r = self.where(site, "elsewhere")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("db (vmid 100) runs on no host of the site (elsewhere)", r.stderr)

    def test_a_guest_proxmox_does_not_hold_stops_it_unless_only_held_guests_are_asked_for(self):
        site = {"kind": "standalone", "host": "pve", "guests": [*self.GUESTS, {"name": "new", "kind": "vm", "vmid": 120}]}
        r = self.where(site, "pve", ("new", "db"))
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("new (vmid 120) runs on no host of the site (None)", r.stderr)
        r = self.where(site, "pve", ("--held", "new", "db"))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "db lxc 100 pve 100.64.0.1\n", "new (vmid 120): Proxmox holds no such guest\n"))
        r = self.where(site, "elsewhere", ("--held", "db"))  # held, by a node that is none of the site's: still refused
        self.assertNotEqual(r.returncode, 0)
        r = self.where(site, "pve", ("--held", "nosuch"))
        self.assertIn("nosuch is not a guest of the site", r.stderr)


class Render(Base):
    def test_waiting_for_add_guest(self):
        out = self.render("--plan-json", self.write("plan.json", plan(waiting=["new-a", "new-b"])),
                          "--plan-text", self.write("plan.txt", "Terraform will perform...\nPlan: 0 to add, 1 to change, 0 to destroy.\n"))
        self.assertIn("Plan: 0 to add, 1 to change, 0 to destroy.", out)
        self.assertIn("Waiting for add-guest", out)
        self.assertIn("`new-a`", out)
        self.assertIn("`new-b`", out)

    def test_pending_restart_from_proxmox(self):
        pending = self.d / "pending"
        self.write("pending/db", "cur hostname: db\ncur memory: 2048\nnew memory: 4096\ndel mp1: local-zfs:subvol-101-disk-1\n")
        self.write("pending/app", "cur cores: 4\ncur name: app\n")
        out = self.render("--pending-dir", str(pending), "--root-only", self.write("root-only.txt", "added app-staging tun\npending-restart app-staging\n"))
        self.assertIn("Pending a restart", out)
        line = next(x for x in out.splitlines() if "`db`" in x)
        self.assertIn("memory", line)
        self.assertIn("mp1", line)
        self.assertIn("`app-staging`", out)
        self.assertNotIn("`app`", out)
        for value in ("4096", "2048", "subvol-101"):
            self.assertNotIn(value, out)

    def test_missing_host_key(self):
        r = self.run_summary("missing-keys", "--site", str(SITE), "--inventory", str(self.inv))
        self.assertEqual((r.returncode, r.stdout), (0, "db lxc 101\n"), r.stderr)  # backup is configure: false
        out = self.render("--host-keys-dir", str(Path(self.write("keys/db", KEY + "\n")).parent))
        self.assertIn("Host keys to pin", out)
        self.assertIn(f"`db`: `{KEY}`", out)
        self.assertNotIn("`app`", out)
        self.assertNotIn("`backup`", out)

    def test_a_host_key_read_through_the_guest_agent(self):
        (self.inv / "known_hosts").write_text("db " + KEY + "\n")
        (self.inv / "known_hosts_guests").write_text("")
        r = self.run_summary("missing-keys", "--site", str(SITE), "--inventory", str(self.inv))
        self.assertEqual(r.stdout, "app-staging vm 110\napp vm 111\n")
        keys = self.d / "keys"
        self.write("keys/app-staging", json.dumps({"exitcode": 0, "exited": 1, "out-data": KEY + " root@app-staging\n"}))
        out = self.render("--host-keys-dir", str(keys))
        self.assertIn(f"`app-staging`: `{KEY} root@app-staging`", out)
        self.assertIn("`app`: not read", out)

    def test_destroys_are_named(self):
        p = plan(change("prod", ["delete"], kind=VM, block="disposable"), change("db", ["update"]))
        out = self.render("--plan-json", self.write("plan.json", p))
        section = out.split("### Destroys")[1].split("###")[0]
        self.assertIn("`prod`", section)
        self.assertIn("remove-device", section)
        self.assertNotIn("`db`", section)
        log = (f'{VM}.disposable["prod"]: Destroying... [id=130]\n{VM}.disposable["prod"]: Destruction complete after 2s\n\n'
               "Apply complete! Resources: 0 added, 0 changed, 1 destroyed.\n")
        section = self.render("--apply-log", self.write("apply.log", log)).split("### Destroyed")[1].split("###")[0]
        self.assertIn("`prod`", section)
        self.assertIn("remove-device", section)
        for quiet in (self.render("--plan-json", self.write("plan.json", plan(change("db", ["update"])))),
                      self.render("--apply-log", self.write("apply.log", "Apply complete! Resources: 0 added, 1 changed, 0 destroyed.\n"))):
            self.assertNotIn("### Destroy", quiet)

    def test_the_admitted_plan_names_its_hash_for_the_apply_run(self):
        sha = "ab" * 32
        out = self.render("--admitted", self.write("admitted.sha256", sha + "\n"))
        section = out.split("### To apply this plan")[1]
        self.assertIn(f"`{sha}`", section)
        self.assertIn("plan_sha256", section)
        for absent in (self.render("--admitted", str(self.d / "none")), self.render("--admitted", self.write("bad.sha256", "not a hash\n"))):
            self.assertNotIn("To apply", absent)

    def test_retired_and_applied(self):
        out = self.render("--retired", self.write("removed.txt", "removed old-a\nremoved old-b\n"),
                          "--apply-log", self.write("apply.log", "x\nApply complete! Resources: 1 imported, 0 added, 0 changed, 0 destroyed.\n"))
        self.assertIn("`old-a`", out)
        self.assertIn("`old-b`", out)
        self.assertIn("Apply complete! Resources: 1 imported, 0 added, 0 changed, 0 destroyed.", out)
        self.assertNotIn("After the apply", out)

    def test_the_plan_made_after_an_apply_follows_it(self):
        failed = self.write("apply.log", "x\nError: creating the container failed\n")
        plan = self.write("after.txt", "  # vm.guest[\"app\"] will be created\nPlan: 1 to add, 0 to change, 0 to destroy.\n")
        out = self.render("--apply-log", failed, "--after-plan", plan)
        apply_, after = out.split("### After the apply")
        self.assertIn("`Error: creating the container failed`", apply_.split("### Apply")[1])
        self.assertIn("`Plan: 1 to add, 0 to change, 0 to destroy.`", after)
        self.assertIn('  # vm.guest["app"] will be created', after.split("<details>")[1])
        clean = self.render("--apply-log", failed, "--after-plan", self.write("none.txt", "No changes. Your infrastructure matches.\n"))
        self.assertIn("`No changes. Your infrastructure matches.`", clean.split("### After the apply")[1])
        missing = self.render("--apply-log", failed, "--after-plan", str(self.d / "absent.txt"))
        self.assertIn("No plan was made", missing.split("### After the apply")[1])
        self.assertNotIn("<details>", missing)
        # No apply ran (the job stopped before it): nothing is said about a plan after it.
        self.assertNotIn("After the apply", self.render("--apply-log", str(self.d / "absent.log"), "--after-plan", plan))


if __name__ == "__main__":
    unittest.main()
