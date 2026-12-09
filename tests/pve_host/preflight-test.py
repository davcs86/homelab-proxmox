#!/usr/bin/env python3
"""pve_host's preflight under --check against fixture facts: it refuses a host without a ZFS root, older than Proxmox VE 8,
not Proxmox at all, not Debian 13 (the package pins' release) or not named in the site file, each with its reason and
before any probe runs; a ZFS root on Proxmox VE 9 passes. Needs the platform checked out beside this repository."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import caller_path, child_env  # noqa: E402

INSTANCE = ROOT / "examples/instance-home"
REACHED = "past the preflight"
GOOD = {"mounts": [{"mount": "/boot/efi", "device": "/dev/nvme0n1p2", "fstype": "vfat"},
                   {"mount": "/", "device": "rpool/ROOT/pve-1", "fstype": "zfs"}],
        "distribution": "Debian", "distribution_major_version": "13", "kernel": "6.14.11-4-pve",
        "packages": {"pve-manager": [{"name": "pve-manager", "version": "9.1.2", "source": "apt"}]}}
FIXTURE_MODULE = """from ansible.module_utils.basic import AnsibleModule
m = AnsibleModule(argument_spec={"facts": {"type": "dict", "required": True}}, supports_check_mode=True)
m.exit_json(changed=False, ansible_facts=m.params["facts"])
"""
# What the probes read on a host whose site file is the example's: the local storage and the example's storages.
STORAGE = [{"storage": "local", "type": "dir", "path": "/var/lib/vz", "content": "iso,vztmpl,backup"},
           {"storage": "local-zfs", "type": "zfspool", "pool": "rpool/data", "content": "images,rootdir", "sparse": 1}]
FAKE = """#!/usr/bin/env python3
import json, sys
open("{log}", "a").write(" ".join(sys.argv) + "\\n")
if sys.argv[1:3] == ["get", "/storage"]:
    print(json.dumps({storage}))
elif sys.argv[1:3] == ["get", "/cluster/resources"]:
    print("[]")
elif sys.argv[0].endswith("ss"):
    print("LISTEN 0 4096 *:8006 *:*")
else:
    sys.exit(3)
"""


def preflight(facts, host="pve", site_edit=None):
    """Runs pve_host's preflight under --check for `host` with `facts`, the example's site file changed by `site_edit`;
    returns (exit code, output, the probes that ran)."""
    with tempfile.TemporaryDirectory() as d:
        instance = Path(d, "instance")
        shutil.copytree(INSTANCE, instance, ignore=shutil.ignore_patterns("secrets"))
        if site_edit:
            site = instance / "nodes/example.yml"
            doc = yaml.safe_load(site.read_text())
            site_edit(doc)
            site.write_text(yaml.safe_dump(doc))
        Path(d, "library").mkdir()
        Path(d, "library/fixture_facts.py").write_text(FIXTURE_MODULE)
        bins, log = Path(d, "bin"), Path(d, "probes.log")
        bins.mkdir()
        for name in ("pvesh", "ss"):
            (bins / name).write_text(FAKE.format(log=log, storage=json.dumps(STORAGE)))
            (bins / name).chmod(0o755)
        Path(d, "hosts.yml").write_text(yaml.safe_dump({"proxmox_hosts": {"hosts": {host: {
            "ansible_connection": "local", "ansible_python_interpreter": sys.executable,
            "pve_host_zfs_reserve_gib": 40, "pve_host_zfs_arc_max_gib": 3}}}}))
        play = [{"hosts": host, "gather_facts": False, "tasks": [
            {"name": "Fixture facts", "fixture_facts": {"facts": facts}},
            {"name": "Preflight", "ansible.builtin.import_role": {"name": "pve_host", "tasks_from": "preflight"}},
            {"name": "Reached", "ansible.builtin.debug": {"msg": REACHED}}]}]
        Path(d, "play.yml").write_text(yaml.safe_dump(play))
        r = subprocess.run(["ansible-playbook", "--check", "-i", str(instance / "inventory/hosts.yml"), "-i", "hosts.yml",
                            "play.yml", "-e", f"pve_site=example instance_dir={instance}"], cwd=d,
                           env=child_env({"ANSIBLE_ROLES_PATH": str(ROOT / "roles"), "ANSIBLE_LIBRARY": str(Path(d, "library")),
                                          "PATH": f"{bins}:{caller_path()}"}),
                           capture_output=True, text=True, check=False)
        return r.returncode, r.stdout + r.stderr, log.read_text() if log.exists() else ""


def with_root(fstype, device):
    return {**GOOD, "mounts": [GOOD["mounts"][0], {"mount": "/", "device": device, "fstype": fstype}]}


class Refusals(unittest.TestCase):
    def refused(self, facts, reason, host="pve", site_edit=None):
        code, out, probes = preflight(facts, host, site_edit)
        self.assertNotEqual(code, 0, out[-2000:])
        self.assertIn(reason, out)
        self.assertNotIn(REACHED, out)
        self.assertEqual(probes, "", "a probe ran before the refusal")

    def test_a_non_zfs_root(self):
        self.refused(with_root("ext4", "/dev/mapper/pve-root"), "the root filesystem is ext4, not ZFS")

    def test_proxmox_ve_7(self):
        self.refused({**GOOD, "distribution_major_version": "11",
                      "packages": {"pve-manager": [{"name": "pve-manager", "version": "7.4-17", "source": "apt"}]}},
                     "Proxmox VE 7.4-17 is older than 8")

    def test_not_proxmox(self):
        self.refused({**GOOD, "packages": {}}, "pve-manager is not installed: not a Proxmox VE host")

    def test_proxmox_ve_8_on_debian_12(self):
        self.refused({**GOOD, "distribution_major_version": "12",
                      "packages": {"pve-manager": [{"name": "pve-manager", "version": "8.4.1", "source": "apt"}]}},
                     "the host package pins (smartmontools, age) are Debian 13 builds")

    def test_a_host_the_site_file_does_not_name(self):
        self.refused(GOOD, "other is not a host of nodes/example.yml", host="other")

    def test_the_zfs_check_comes_first(self):
        self.refused({**with_root("ext4", "/dev/sda1"), "packages": {}}, "not ZFS")


class SiteValuesReachingRoot(unittest.TestCase):
    """The role refuses what the schema refuses, so a site value set through the inventory cannot pass either."""

    def refused(self, edit, reason):
        Refusals.refused(self, GOOD, reason, site_edit=edit)

    def test_a_backup_job_never_runs_a_script_or_writes_outside_its_storage(self):
        for key in ("script", "dumpdir", "tmpdir"):
            with self.subTest(key=key):
                self.refused(lambda d, k=key: d["backup_jobs"][0].update({k: "/usr/local/bin/x"}), "backup job pve-setup-guests")

    def test_storage_types_and_options_are_allowlisted(self):
        self.refused(lambda d: d["storage"][0].update(type="cifs"), "storage local-zfs")
        self.refused(lambda d: d["storage"][0].update(path="/srv"), "storage local-zfs")

    def test_storage_paths_stay_away_from_etc_and_roots_home(self):
        for bad in ("/", "/etc/pve", "/root/x", "/srv/../etc", "srv"):
            with self.subTest(bad=bad):
                self.refused(lambda d, b=bad: d["storage"].append({"storage": "data", "type": "dir", "path": b}), "storage data")

    def test_a_guest_storage_is_a_storage_id(self):
        def edit(d):
            d["guests"][0]["disks"][0]["storage"] = "../x"
            d["storage"][0]["storage"] = "local-zfs"
        self.refused(edit, "is not a storage id")


class Allowlists(unittest.TestCase):
    """roles/pve_host/vars/main.yml (which no inventory value outranks) and the site schema list the same options."""

    def setUp(self):
        self.vars = yaml.safe_load((ROOT / "roles/pve_host/vars/main.yml").read_text())
        self.defs = json.loads((ROOT / "schemas/site.schema.json").read_text())["$defs"]

    def test_storage_types_and_options(self):
        storage = self.defs["storage_definition"]
        self.assertEqual(storage["properties"]["type"]["enum"], list(self.vars["pve_host_storage_options"]))
        by_type = {c["if"]["properties"]["type"]["const"]: c["then"]["propertyNames"]["enum"] for c in storage["allOf"]}
        self.assertEqual(by_type, self.vars["pve_host_storage_options"])
        self.assertEqual(set(storage["properties"]), {k for v in by_type.values() for k in v})
        for key in self.vars["pve_host_storage_path_options"]:
            self.assertEqual(storage["properties"][key], {"$ref": "#/$defs/host_path"})
        self.assertEqual(self.defs["host_path"]["pattern"], self.vars["pve_host_host_path_pattern"])
        self.assertEqual(self.defs["storage_id"]["pattern"], self.vars["pve_host_storage_id_pattern"])

    def test_backup_job_options(self):
        job = self.defs["backup_job"]
        self.assertEqual(list(job["properties"]), self.vars["pve_host_backup_job_options"])
        self.assertEqual(job["properties"]["id"]["pattern"], self.vars["pve_host_job_id_pattern"])
        self.assertFalse({"script", "dumpdir", "tmpdir"} & set(job["properties"]))

    def test_the_defaults_privileges_are_within_the_literal_allowlist(self):
        defaults = yaml.safe_load((ROOT / "roles/pve_host/defaults/main.yml").read_text())
        self.assertLessEqual(set(defaults["pve_host_terraform_privileges"]), set(self.vars["pve_host_allowed_privileges"]))


class Passes(unittest.TestCase):
    def test_a_zfs_root_on_proxmox_ve_9(self):
        code, out, probes = preflight(GOOD)
        self.assertEqual(code, 0, out[-3000:])
        self.assertIn(REACHED, out)
        self.assertIn("get /storage", probes)


if __name__ == "__main__":
    unittest.main()
