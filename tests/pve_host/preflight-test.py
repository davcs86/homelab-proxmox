#!/usr/bin/env python3
"""pve_host's preflight under --check against fixture facts: it refuses a host without a ZFS root, older than Proxmox VE 9,
not Proxmox at all, not Debian 13 (the package pins' release) or not named in the site file, each with its reason and
before any probe runs; a ZFS root on Proxmox VE 9 passes. Needs the platform checked out beside this repository."""
import importlib.util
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
# As Ansible gathers them on a host whose root is ZFS: its mount facts list no dataset, so they have no entry for "/".
GOOD = {"mounts": [{"mount": "/boot/efi", "device": "/dev/nvme0n1p2", "fstype": "vfat"}],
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
import json, os, sys
if not sys.argv[0].endswith("findmnt"):  # where the root is mounted is read before the refusals; the log is of the probes after
    open("{log}", "a").write(" ".join([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
state = json.load(open("{state}"))
if sys.argv[1:3] == ["get", "/storage"]:
    print(json.dumps(state["storage"]))
elif sys.argv[1:3] == ["get", "/cluster/resources"]:
    print(json.dumps(state["resources"]))
elif sys.argv[1] == "get" and sys.argv[2] in state["configs"]:
    print(json.dumps(state["configs"][sys.argv[2]]))
elif sys.argv[0].endswith("findmnt") and sys.argv[1:] == ["-n", "-o", "SOURCE,FSTYPE", "/"]:
    print(*state["root"])
elif sys.argv[0].endswith("ss"):
    print("LISTEN 0 4096 *:8006 *:*")
elif sys.argv[0].endswith("qm") and sys.argv[1] in ("create", "template"):
    pass
else:
    sys.exit(3)
"""
EXISTING = {"vmid": 9000, "name": "tpl-debian13", "template": 1, "node": "pve", "status": "stopped", "type": "qemu"}


def preflight(facts, host="pve", site_edit=None, resources=(), configs=None, tasks_from=(), check=True):
    """Runs pve_host's preflight (then `tasks_from`), under --check unless `check` is false, for `host` with `facts`, the
    example's site file changed by `site_edit`, and fake pvesh, qm and ss; returns (exit code, output, the commands that ran)."""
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
        # findmnt answers with the root the facts name, or the ZFS root they cannot name.
        root = next(([m["device"], m["fstype"]] for m in facts.get("mounts", []) if m["mount"] == "/"), ["rpool/ROOT/pve-1", "zfs"])
        Path(d, "state.json").write_text(json.dumps({"storage": STORAGE, "resources": list(resources), "configs": configs or {},
                                                     "root": root}))
        for name in ("pvesh", "ss", "qm", "findmnt"):
            (bins / name).write_text(FAKE.format(log=log, state=Path(d, "state.json")))
            (bins / name).chmod(0o755)
        Path(d, "hosts.yml").write_text(yaml.safe_dump({"proxmox_hosts": {"hosts": {host: {
            "ansible_connection": "local", "ansible_python_interpreter": sys.executable,
            "pve_host_zfs_reserve_gib": 40}}}}))
        play = [{"hosts": host, "gather_facts": False, "tasks": [
            {"name": "Fixture facts", "fixture_facts": {"facts": facts}},
            {"name": "Preflight", "ansible.builtin.import_role": {"name": "pve_host", "tasks_from": "preflight"}},
            *({"name": f"Then {name}", "ansible.builtin.import_role": {"name": "pve_host", "tasks_from": name}} for name in tasks_from),
            {"name": "Reached", "ansible.builtin.debug": {"msg": REACHED}}]}]
        Path(d, "play.yml").write_text(yaml.safe_dump(play))
        r = subprocess.run(["ansible-playbook", *(["--check"] if check else []), "-i", str(instance / "inventory/hosts.yml"), "-i", "hosts.yml",
                            "play.yml", "-e", f"pve_site=example instance_dir={instance}",
                            "-e", json.dumps({"proxmox_host_addresses": {host: "100.64.0.20"}})], cwd=d,  # as the workflow passes them
                           env=child_env({"ANSIBLE_ROLES_PATH": str(ROOT / "roles"), "ANSIBLE_LIBRARY": str(Path(d, "library")),
                                          "PATH": f"{bins}:{caller_path()}", "PYTHONDONTWRITEBYTECODE": "1"}),  # no .pyc in roles/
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
                     "Proxmox VE 7.4-17 is older than 9")

    def test_not_proxmox(self):
        self.refused({**GOOD, "packages": {}}, "pve-manager is not installed: not a Proxmox VE host")

    def test_proxmox_ve_8(self):
        for release in ("12", "13"):
            with self.subTest(debian=release):
                self.refused({**GOOD, "distribution_major_version": release,
                              "packages": {"pve-manager": [{"name": "pve-manager", "version": "8.4.1", "source": "apt"}]}},
                             "Proxmox VE 8.4.1 is older than 9")

    def test_proxmox_ve_9_on_debian_12(self):
        self.refused({**GOOD, "distribution_major_version": "12"}, "the host package pins (smartmontools, age) are Debian 13 builds")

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

    def test_a_dir_path_is_under_a_data_root(self):
        for path in ("/srv/pve", "/tank2/pve", "/mnt/database"):
            with self.subTest(path=path):
                self.refused(lambda d, p=path: d["storage"].append({"storage": "srv", "type": "dir", "path": p}),
                             f"storage srv: path '{path}' is not under one of data_roots")
        self.refused(lambda d: d.pop("data_roots"), "storage data: path '/mnt/data/pve' is not under one of data_roots")

    def test_a_bind_host_path_is_under_a_data_root(self):
        self.refused(lambda d: d["guests"][0]["root_only"].append("bind:/srv/media:/srv/media"),
                     "guest db: bind host path '/srv/media' is not under one of data_roots")
        self.refused(lambda d: d["guests"][0]["root_only"].append("bind:/usr/sbin:/x"), "guest db: 'bind:/usr/sbin:/x'")
        self.refused(lambda d: d["guests"][0]["root_only"].append("bind:/tank/../etc:/x"), "guest db: 'bind:/tank/../etc:/x'")
        self.refused(lambda d: d.update(data_roots=["/var"]) or d["guests"][0]["root_only"].append("bind:/var:/x"),
                     "guest db: 'bind:/var:/x'")

    def test_an_nfs_path_is_its_mnt_pve_directory(self):
        nas = {"storage": "nas", "type": "nfs", "server": "192.0.2.10", "export": "/export/pve"}
        self.refused(lambda d: d["storage"].append(nas | {"path": "/srv/nas"}), "storage nas: path '/srv/nas' is not /mnt/pve/nas")
        self.refused(lambda d: d["storage"].append(nas | {"path": "/var/lib/homelab"}), "storage nas in nodes/example.yml")
        self.refused(lambda d: d["storage"].append(nas | {"options": "vers=4.2 x"}), "storage nas in nodes/example.yml")

    def test_a_data_root_is_above_the_floor(self):
        for root in ("/usr", "/var/lib/pve-cluster", "/boot/efi", "/etc/pve", "/tank/", "/var", "/var/lib", "/home/x", "/var/lib/vz"):
            with self.subTest(root=root):
                self.refused(lambda d, r=root: d.update(data_roots=[r]), f"data_roots: '{root}'")

    def test_a_guest_storage_is_a_storage_id(self):
        def edit(d):
            d["guests"][0]["disks"][0]["storage"] = "../x"
            d["storage"][0]["storage"] = "local-zfs"
        self.refused(edit, "is not a storage id")


class TemplateResume(unittest.TestCase):
    """templates.yml, run for real with fake pvesh and qm: a new template's VM left by an interrupted run is made a
    template only when nothing but this role could have made it."""
    NEW = {"name": "tpl-new", "vmid": 9001, "existing": False, "image": "debian-13-genericcloud-amd64.img"}
    CONFIG = "/nodes/pve/qemu/9001/config"
    OURS = {"name": "tpl-new", "scsi0": "local-zfs:vm-9001-disk-0,size=3G", "ide2": "local-zfs:vm-9001-cloudinit,media=cdrom",
            "scsihw": "virtio-scsi-single", "boot": "order=scsi0", "digest": "x"}

    def run_templates(self, vm=None, config=None):
        resources = [EXISTING] + ([{"vmid": 9001, "name": "tpl-new", "template": 0, "node": "pve", "status": "stopped",
                                    "type": "qemu"} | vm] if vm is not None else [])
        code, out, ran = preflight(GOOD, site_edit=lambda d: d["templates"].append(dict(self.NEW)), resources=resources,
                                   configs={self.CONFIG: config if config is not None else self.OURS}, tasks_from=("templates",),
                                   check=False)
        return code, out, [line for line in ran.splitlines() if line.startswith("qm ")]

    def test_an_absent_vm_is_created_then_templated(self):
        code, out, qm = self.run_templates()
        self.assertEqual(code, 0, out[-2000:])
        self.assertEqual([c.split()[:3] for c in qm], [["qm", "create", "9001"], ["qm", "template", "9001"]])

    def test_the_template_already_made_is_left_alone(self):
        code, out, qm = self.run_templates({"template": 1})
        self.assertEqual((code, qm), (0, []), out[-2000:])

    def test_a_stopped_vm_of_this_name_with_only_the_imported_disk_is_templated(self):
        for config in (self.OURS, {k: v for k, v in self.OURS.items() if k != "ide2"}):
            with self.subTest(config=sorted(config)):
                code, out, qm = self.run_templates({}, config)
                self.assertEqual((code, qm), (0, ["qm template 9001"]), out[-2000:])

    def test_anything_else_at_that_vmid_is_refused(self):
        for vm, config in (({"name": "other"}, None), ({"status": "running"}, None), ({}, self.OURS | {"scsi1": "local-zfs:vm-9001-disk-1"}),
                           ({}, self.OURS | {"efidisk0": "local-zfs:vm-9001-disk-2"}), ({}, self.OURS | {"ide2": "local:iso/x.iso,media=cdrom"}),
                           ({}, self.OURS | {"unused0": "local-zfs:vm-9001-disk-3"})):
            with self.subTest(vm=vm, config=config):
                code, out, qm = self.run_templates(vm, config)
                self.assertNotEqual(code, 0, out[-2000:])
                self.assertIn("template tpl-new: vmid 9001", out)
                self.assertEqual(qm, [])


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
        self.assertEqual(self.defs["storage_id"]["pattern"], self.vars["pve_host_storage_id_pattern"])

    def test_the_path_floor_and_the_patterns_built_from_it(self):
        floor = ["/" + p for p in self.vars["pve_host_path_floor"]]  # the role names them under / (no literal root's home)
        self.assertEqual(self.defs["path_floor"]["enum"], floor)
        for p in floor:
            self.assertRegex(p, r"^(/[a-z0-9-]+)+$")
        ancestors = []
        for p in floor:
            parts = p.split("/")[1:]
            ancestors += [a for a in ("/" + "/".join(parts[:i]) for i in range(1, len(parts))) if a not in floor + ancestors]
        self.assertEqual(ancestors, ["/var", "/var/lib"])
        spec = importlib.util.spec_from_file_location("pve_host_filters", ROOT / "roles/pve_host/filter_plugins/pve_host.py")
        filters = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(filters)
        self.assertEqual(filters.pve_host_floor_ancestors(self.vars["pve_host_path_floor"]), [a[1:] for a in ancestors])
        self.assertEqual(self.vars["pve_host_path_floor_ancestors"], "{{ pve_host_path_floor | pve_host_floor_ancestors }}")
        alternation, above = "|".join(p[1:] for p in floor), "|".join(a[1:] for a in ancestors)
        host = rf"^(?!/({alternation})(/|$))(?!/({above})$)(?!.*/\.{{1,2}}(/|$))(/[A-Za-z0-9._-]+)+$"
        rendered = {k: self.vars[k].replace("{{ pve_host_path_floor | join('|') }}", alternation)
                    .replace("{{ pve_host_path_floor_ancestors | join('|') }}", above)
                    for k in ("pve_host_host_path_pattern", "pve_host_bind_pattern")}
        self.assertEqual(rendered["pve_host_host_path_pattern"], host)
        self.assertEqual(self.defs["host_path"]["pattern"], host)
        bind = next(c["pattern"] for c in self.defs["root_only_lxc"]["anyOf"] if c.get("pattern", "").startswith("^bind:"))
        self.assertEqual(bind, rf"^bind:(?!/({alternation})[/:])(?!/({above}):)(/(?!\.\.?[/:])[^/:\s]+)+:(/(?!\.\.?(/|$))[^/:\s]+)+$")
        self.assertEqual(rendered["pve_host_bind_pattern"], bind)
        self.assertEqual(self.defs["storage_definition"]["properties"]["options"]["pattern"], self.vars["pve_host_nfs_options_pattern"])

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
        for version in ("9.1.2", "9.10.0"):
            with self.subTest(version=version):
                code, out, probes = preflight({**GOOD, "packages": {"pve-manager": [{"name": "pve-manager", "version": version,
                                                                                     "source": "apt"}]}})
                self.assertEqual(code, 0, out[-3000:])
                self.assertIn(REACHED, out)
                self.assertIn("get /storage", probes)


if __name__ == "__main__":
    unittest.main()
