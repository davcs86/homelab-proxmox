#!/usr/bin/env python3
"""Site files (schemas/site.schema.json) and scripts/compat-check.py, which home-check runs: every nodes/*.yml of a config
validates, and the config's platform pin is a commit whose `# vX.Y.Z` comment is the tag the platform gives that commit,
inside compat.yml's `platform:` range. The platform is a throwaway git repository whose scripts are the checkout beside
this one, so its tags are the test's own. The example is in the node layout (docs/runbooks/proxmox-nodes.md), which the
platform's check_instance.py checks. Needs the platform checked out beside this repository."""
import copy
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import child_env  # noqa: E402
import hujson2json  # noqa: E402

SCHEMA = ROOT / "schemas/site.schema.json"
EXAMPLE = ROOT / "examples/instance-home"
SITE = EXAMPLE / "nodes/example.yml"
CHECK = ROOT / "scripts/compat-check.py"
REPO = "o/homelab-platform"
HOME_CALL = "o/homelab-proxmox/.github/workflows/home-check.yml@" + "e" * 40
FLOOR = ["/root", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/dev", "/proc", "/sys", "/run",
         "/var/lib/homelab", "/var/lib/pve-cluster", "/var/lib/dpkg", "/var/lib/apt", "/var/backups", "/etc/pve", "/home",
         "/var/spool", "/var/lib/lxc", "/var/lib/systemd", "/var/lib/vz"]
ANCESTORS = ["/var", "/var/lib"]  # a root or bind of one of these holds a floor entry
VM_OPTIONS = {"cpu": "host", "agent": True, "scsihw": "virtio-scsi-single", "ostype": "l26", "serial0": "socket", "vga": "serial0"}


def example():
    return yaml.safe_load(SITE.read_text())


def errors(doc):
    return sorted(Draft202012Validator(json.loads(SCHEMA.read_text())).iter_errors(doc), key=lambda e: list(e.absolute_path))


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], env=child_env(), capture_output=True, text=True, check=True).stdout.strip()


def guest(doc, name):
    return next(g for g in doc["guests"] if g["name"] == name)


class Schema(unittest.TestCase):
    def assert_fails(self, doc, *words):
        found = errors(doc)
        self.assertTrue(found, "the schema accepted it")
        text = "\n".join(f"{list(e.absolute_path)} {e.message}" for e in found)
        for w in words:
            self.assertIn(w, text)

    def test_the_example_passes(self):
        self.assertEqual([e.message for e in errors(example())], [])

    def test_a_cluster_passes_with_members_and_a_state_host(self):
        doc = example()
        hb, arc = doc.pop("heartbeat"), doc.pop("arc_max_mib")
        doc.pop("host")
        doc |= {"kind": "cluster", "state_host": "pve-a",
                "members": [{"name": "pve-a", "heartbeat": hb, "arc_max_mib": arc},
                            {"name": "pve-b", "heartbeat": hb | {"pools": ["tank"]}, "arc_max_mib": arc}]}
        for g in doc["guests"]:
            g["member"] = "pve-a"
        self.assertEqual([e.message for e in errors(doc)], [])
        for g in doc["guests"]:
            del g["member"]
        self.assert_fails(doc, "'member' is a required property")

    def test_a_standalone_site_has_no_members_and_its_guests_no_member(self):
        for change in ({"members": []}, {"state_host": "pve"}):
            self.assert_fails(example() | change, next(iter(change)))
        doc = example()
        doc["guests"][0]["member"] = "pve"
        self.assert_fails(doc, "member")
        doc = example()
        del doc["heartbeat"]
        self.assert_fails(doc, "'heartbeat' is a required property")

    def test_node_names_the_proxmox_node_of_a_standalone_site_only(self):
        self.assertEqual([e.message for e in errors(example() | {"node": "pve01"})], [])
        self.assert_fails(example() | {"node": "PVE 01"}, "node")
        doc = example()
        hb, arc = doc.pop("heartbeat"), doc.pop("arc_max_mib")
        doc.pop("host")
        doc |= {"kind": "cluster", "state_host": "pve-a", "members": [{"name": "pve-a", "heartbeat": hb, "arc_max_mib": arc}],
                "node": "pve01"}
        for g in doc["guests"]:
            g["member"] = "pve-a"
        self.assert_fails(doc, "node")

    def test_a_guest_may_name_the_endpoint_its_host_pushes_for_it(self):
        doc = example()
        self.assertFalse([g for g in doc["guests"] if "heartbeat_endpoint" in g])  # optional
        doc["guests"][0]["heartbeat_endpoint"] = "home_guest-db"
        self.assertEqual([e.message for e in errors(doc)], [])
        for bad in ("guest-db", "Home_guest-db", "", 5, {"endpoint": "home_guest-db"}):
            doc["guests"][0]["heartbeat_endpoint"] = bad
            self.assert_fails(doc, "heartbeat_endpoint")

    def test_a_node_may_state_compressed_swap_in_ram_in_mib(self):
        self.assertNotIn("zram_swap_mib", example())  # optional: without it a node gets no swap
        self.assertEqual([e.message for e in errors(example() | {"zram_swap_mib": 4096})], [])
        for bad in (0, 63, 3.5, "4096"):
            self.assert_fails(example() | {"zram_swap_mib": bad}, "zram_swap_mib")
        doc = example()
        hb, arc = doc.pop("heartbeat"), doc.pop("arc_max_mib")
        doc.pop("host")
        doc |= {"kind": "cluster", "state_host": "pve-a",
                "members": [{"name": "pve-a", "heartbeat": hb, "arc_max_mib": arc, "zram_swap_mib": 2048}]}
        for g in doc["guests"]:
            g["member"] = "pve-a"
        self.assertEqual([e.message for e in errors(doc)], [])
        self.assert_fails(doc | {"zram_swap_mib": 2048}, "zram_swap_mib")  # a cluster states it per member

    def test_a_node_may_state_the_compression_of_that_swap(self):
        self.assertEqual([e.message for e in errors(example() | {"zram_swap_mib": 4096, "zram_swap_algorithm": "zstd"})], [])
        for bad in ("gzip", "", 1):
            self.assert_fails(example() | {"zram_swap_mib": 4096, "zram_swap_algorithm": bad}, "zram_swap_algorithm")

    def test_the_arc_cap_is_required_of_every_node_in_mib(self):
        self.assertEqual(example()["arc_max_mib"], 4096)
        doc = example()
        del doc["arc_max_mib"]
        self.assert_fails(doc, "'arc_max_mib' is a required property")
        for bad in (0, 63, 3.5, "4096"):
            self.assert_fails(example() | {"arc_max_mib": bad}, "arc_max_mib")
        doc = example()
        hb, arc = doc.pop("heartbeat"), doc.pop("arc_max_mib")
        doc.pop("host")
        doc |= {"kind": "cluster", "state_host": "pve-a", "members": [{"name": "pve-a", "heartbeat": hb, "arc_max_mib": arc}]}
        for g in doc["guests"]:
            g["member"] = "pve-a"
        self.assertEqual([e.message for e in errors(doc)], [])
        self.assert_fails(doc | {"arc_max_mib": arc}, "arc_max_mib")
        del doc["members"][0]["arc_max_mib"]
        self.assert_fails(doc, "'arc_max_mib' is a required property")

    def test_state_sets_a_guest_terraform_creates_up_or_down(self):
        def created(**keys):
            doc = example()
            g = guest(doc, "app")
            del g["adopted"]
            g.update(keys)
            return doc

        for state in ("up", "down"):
            self.assertEqual([e.message for e in errors(created(state=state))], [])
        self.assert_fails(created(state="off"), "state")
        for other in ({"adopted": True}, {"retired": True}, {"unmanaged_reason": "kept by hand"}):
            with self.subTest(other=other):
                self.assert_fails(created(state="down", **other), next(iter(other)))

    def test_an_unknown_key_fails_naming_it(self):
        for where in ("site", "guest", "heartbeat", "image", "template"):
            doc = example()
            target = {"site": doc, "guest": doc["guests"][0], "heartbeat": doc["heartbeat"], "image": doc["images"][0],
                      "template": doc["templates"][0]}[where]
            target["colour"] = "blue"
            with self.subTest(where=where):
                self.assert_fails(doc, "'colour' was unexpected")

    def test_secrets_is_shared_or_node(self):
        for value, ok in (("shared", True), ("node", True), ("other", False)):
            doc = example()
            doc["guests"][0]["secrets"] = value
            with self.subTest(value=value):
                (self.assertEqual if ok else self.assertNotEqual)(errors(doc), [])

    def test_unmanaged_reason_only_with_adopted_false(self):
        for adopted, ok in ((False, True), (None, True), (True, False)):
            doc = example()
            g = doc["guests"][0]
            g.pop("adopted", None)
            if adopted is not None:
                g["adopted"] = adopted
            g["unmanaged_reason"] = "its raw lxc lines differ from what the API reports"
            with self.subTest(adopted=adopted):
                (self.assertEqual if ok else self.assertNotEqual)(errors(doc), [])

    def test_root_only_items(self):
        lxc = ["tun", "keyctl", "fuse", "mount:nfs", "bind:/tank/media:/srv/media", "bind:/etcetera:/srv", "bind:/tank/.media:/m"]
        bad_lxc = ["hostpci:0000:01:00.0", "nesting", "TUN", "mount:", "bind:/tank", "bind:relative:/srv", "bind:/root/x:/srv",
                   "bind:/etc/pve:/srv", "bind:/:/srv", "bind:/tank/../root:/srv", "bind:/etc:/srv", "bind:/root:/srv",
                   "bind://:/srv", "bind:/.:/srv", "bind://etc:/srv", "bind:/./etc:/srv", "bind:/tank/.:/s", "bind:/tank/..:/s",
                   "bind:/tank/:/srv", "bind:/tank//media:/srv", "bind:/tank:/srv/", "bind:/tank:/srv/./x", "bind:/tank:/srv/../x",
                   "bind:/tank://srv", "bind:/tank:/", "bind:/tank:srv"]
        bad_lxc += [f"bind:{p}{tail}:/srv" for p in FLOOR for tail in ("", "/x")] + [f"bind:{p}:/srv" for p in ANCESTORS]
        lxc += ["bind:/var/x:/srv", "bind:/var/lib/x:/srv", "bind:/variant:/srv"]
        lxc += ["bind:/usrx:/srv", "bind:/var/lib/homelabx:/srv", "bind:/libx:/srv"]
        for items, ok in [([i], True) for i in lxc] + [([i], False) for i in bad_lxc] + [(["tun", "tun"], False)]:
            doc = example()
            guest(doc, "db")["root_only"] = items
            with self.subTest(kind="lxc", items=items):
                (self.assertEqual if ok else self.assertNotEqual)(errors(doc), [])
        for item, ok in (("hostpci:0000:01:00.0", True), ("hostpci:01:00", True), ("tun", False), ("hostpci:zz", False)):
            doc = example()
            guest(doc, "backup")["root_only"] = [item]
            with self.subTest(kind="vm", item=item):
                (self.assertEqual if ok else self.assertNotEqual)(errors(doc), [])

    def test_a_guest_terraform_creates_names_its_template_and_shape(self):
        new = {"name": "new", "kind": "vm", "vmid": 120, "template": "tpl-debian13", "cores": 1, "memory": 1024,
               "disks": [{"storage": "local-zfs", "size": 8}], "network": [{"bridge": "vmbr0"}], "options": VM_OPTIONS}
        doc = example()
        doc["guests"].append(new)
        self.assertEqual(errors(doc), [])
        for key in ("template", "cores", "memory", "disks", "network", "options"):
            for extra in ({}, {"adopted": False}, {"retired": False}):
                doc = example()
                doc["guests"].append({k: v for k, v in new.items() if k != key} | extra)
                with self.subTest(missing=key, extra=extra):
                    self.assert_fails(doc, f"'{key}' is a required property")
        for extra in ({"adopted": True}, {"retired": True}, {"unmanaged_reason": "kept by hand"}):
            doc = example()
            doc["guests"].append({"name": "new", "kind": "vm", "vmid": 120} | extra)
            with self.subTest(extra=extra):
                self.assertEqual(errors(doc), [])

    def test_a_managed_lxc_states_unprivileged(self):
        doc = example()
        del guest(doc, "db")["options"]["unprivileged"]
        self.assert_fails(doc, "'unprivileged' is a required property")
        doc = example()
        del guest(doc, "db")["options"]
        self.assert_fails(doc, "'options' is a required property")
        for extra in ({"retired": True}, {"adopted": False, "unmanaged_reason": "kept by hand"}):
            doc = example()
            doc["guests"].append({"name": "old", "kind": "lxc", "vmid": 130} | extra)
            with self.subTest(extra=extra):
                self.assertEqual(errors(doc), [])

    def test_an_adopted_guests_cpu_and_balloon_settings(self):
        """What an existing guest holds and the provider would otherwise reset on import: a VM's sockets, NUMA and balloon
        minimum, an LXC's CPU limit. Each on its own kind only."""
        vm, lxc = {"sockets": 4, "numa": True, "balloon": 512}, {"cpulimit": 2}
        doc = example()
        guest(doc, "backup")["options"] = guest(doc, "backup").get("options", {}) | vm
        guest(doc, "db")["options"] |= lxc
        self.assertEqual(errors(doc), [])
        for name, options in (("db", vm), ("backup", lxc)):
            for key, value in options.items():
                doc = example()
                guest(doc, name)["options"] = guest(doc, name).get("options", {}) | {key: value}
                with self.subTest(guest=name, key=key):
                    self.assertNotEqual(errors(doc), [])
        for key, bad in (("sockets", 0), ("sockets", "4"), ("numa", 1), ("balloon", -1), ("cpulimit", -1), ("cpulimit", "2")):
            doc = example()
            name = "db" if key == "cpulimit" else "backup"
            guest(doc, name)["options"] = guest(doc, name).get("options", {}) | {key: bad}
            with self.subTest(key=key, bad=bad):
                self.assertNotEqual(errors(doc), [])

    def test_a_created_lxc_states_swap(self):
        new = {"name": "new", "kind": "lxc", "vmid": 120, "template": "debian-13-standard_13.1-2_amd64.tar.zst", "cores": 1,
               "memory": 512, "disks": [{"storage": "local-zfs", "size": 8}], "network": [{"name": "eth0", "bridge": "vmbr0"}],
               "options": {"unprivileged": True, "swap": 0}}
        doc = example()
        doc["guests"].append(new)
        self.assertEqual(errors(doc), [])
        doc["guests"][-1] = new | {"options": {"unprivileged": True}}
        self.assert_fails(doc, "'swap' is a required property")

    def test_a_created_vm_states_every_option_and_runs_the_agent(self):
        new = {"name": "new", "kind": "vm", "vmid": 120, "template": "tpl-debian13", "cores": 1, "memory": 1024,
               "disks": [{"storage": "local-zfs", "size": 8}], "network": [{"bridge": "vmbr0"}], "options": VM_OPTIONS}
        doc = example()
        doc["guests"].append(new | {"options": VM_OPTIONS | {"agent": False}})
        self.assert_fails(doc, "True was expected")
        for key in VM_OPTIONS:
            doc = example()
            doc["guests"].append(new | {"options": {k: v for k, v in VM_OPTIONS.items() if k != key}})
            with self.subTest(missing=key):
                self.assert_fails(doc, f"'{key}' is a required property")
        doc = example()
        del guest(doc, "app")["options"]
        self.assertEqual(errors(doc), [], "an adopted VM's options are optional")

    def test_option_keys_follow_the_kind(self):
        doc = example()
        guest(doc, "db")["options"]["cpu"] = "host"
        self.assert_fails(doc, "cpu")
        doc = example()
        guest(doc, "app")["options"]["unprivileged"] = True
        self.assert_fails(doc, "unprivileged")
        doc = example()
        guest(doc, "app")["options"]["scsihw"] = "virtio"
        self.assert_fails(doc, "scsihw")

    def test_a_disk_storage_is_a_storage_id_never_a_path(self):
        for bad in ("/tank/x", "../x", "local-zfs/sub", "x", "-x", "x."):
            doc = example()
            guest(doc, "db")["disks"][0]["storage"] = bad
            self.assert_fails(doc, "storage")
        doc = example()
        guest(doc, "db")["disks"][0]["storage"] = "Tank_1.ssd-2"
        self.assertEqual([e.message for e in errors(doc)], [])

    def test_features_are_what_a_token_may_set_and_lxc_only(self):
        doc = example()
        guest(doc, "db")["features"] = ["keyctl"]
        self.assert_fails(doc, "keyctl")
        doc = example()
        guest(doc, "backup")["features"] = ["nesting"]
        self.assert_fails(doc, "features")

    def test_a_built_template_names_its_image(self):
        doc = example()
        doc["templates"].append({"name": "tpl-new", "vmid": 9001, "existing": False})
        self.assert_fails(doc, "'image' is a required property")
        doc["templates"][-1]["image"] = doc["images"][0]["name"]
        self.assertEqual(errors(doc), [])

    def test_backup_jobs_set_only_allowed_options(self):
        for key, value in (("script", "/usr/local/bin/x"), ("dumpdir", "/srv"), ("tmpdir", "/srv"), ("exclude-path", "/x"),
                           ("performance", "max-workers=2")):
            doc = example()
            doc["backup_jobs"][0][key] = value
            with self.subTest(key=key):
                self.assert_fails(doc, f"'{key}' was unexpected")
        for key, value in (("notes-template", "a\nb"), ("id", "../x"), ("prune-backups", "keep-daily=7;x"), ("mode", "kill")):
            doc = example()
            doc["backup_jobs"][0][key] = value
            with self.subTest(key=key):
                self.assert_fails(doc, key)
        doc = example()
        doc["backup_jobs"][0] |= {"vmid": "101,105", "exclude": 110, "notes-template": "{{guestname}}", "enabled": True}
        del doc["backup_jobs"][0]["all"]
        self.assertEqual([e.message for e in errors(doc)], [])

    def test_storage_is_an_allowed_type_with_its_options(self):
        for change, word in (({"type": "cifs"}, "'cifs' is not one of"), ({"type": "pbs"}, "'pbs' is not one of"),
                             ({"path": "/srv/x"}, "'path' is not one of"), ({"script": "x"}, "'script' was unexpected"),
                             ({"is_mountpoint": "/x"}, "'is_mountpoint' was unexpected")):
            doc = example()
            doc["storage"][0] |= change
            with self.subTest(change=change):
                self.assert_fails(doc, word)

    def test_a_dir_path_is_absolute_normalised_and_above_the_floor(self):
        for bad in ["/", "srv/x", "/srv//x", "/srv/./x", "/srv/../etc", "/srv/x/", "/srv/x y"] + [p + tail for p in FLOOR for tail in ("", "/x")] + ANCESTORS:
            doc = example()
            doc["storage"].append({"storage": "data", "type": "dir", "path": bad})
            with self.subTest(bad=bad):
                self.assert_fails(doc, "path")

    def test_an_nfs_path_is_under_mnt_pve_and_its_export_absolute_and_normalised(self):
        nas = {"storage": "nas", "type": "nfs", "server": "nas.example.com", "export": "/export/pve", "path": "/mnt/pve/nas"}
        for key, bad in [("path", p) for p in ("/srv/nas", "/mnt/pve", "/mnt/pve/nas/x", "/mnt/pve/../nas")] + \
                        [("export", p) for p in ("/", "export", "/export//pve", "/export/../pve", "/export/pve/")]:
            doc = example()
            doc["storage"].append(nas | {key: bad})
            with self.subTest(key=key, bad=bad):
                self.assert_fails(doc, key)
        doc = example()
        doc["storage"].append(nas | {"options": "vers=4.2"})
        doc["storage"].append({k: v for k, v in nas.items() if k != "path"} | {"storage": "nas2"})
        self.assertEqual([e.message for e in errors(doc)], [])
        doc["storage"][-1]["options"] = "vers=4.2 x"
        self.assert_fails(doc, "options")

    def test_a_zfspool_takes_no_mountpoint(self):
        doc = example()
        doc["storage"][0]["mountpoint"] = "/rpool/data"
        self.assert_fails(doc, "'mountpoint' is not one of")

    def test_data_roots_are_directories_above_the_floor(self):
        for roots in (["/tank"], ["/tank", "/mnt/data"], ["/srv/pve"], ["/usrx"], ["/var/lib/homelab-data"], ["/var/tank"],
                      ["/var/lib/data"], ["/varx"]):
            doc = example() | {"data_roots": roots}
            with self.subTest(roots=roots):
                self.assertEqual([e.message for e in errors(doc)], [])
        bad = [["/"], [], ["tank"], ["/tank/"], ["/tank/../etc"], ["/tank//x"], ["/tank", "/tank"]]
        bad += [[p + tail] for p in FLOOR for tail in ("", "/x")] + [[p] for p in ANCESTORS]
        for roots in bad:
            doc = example() | {"data_roots": roots}
            with self.subTest(roots=roots):
                self.assert_fails(doc, "data_roots")

    def test_heartbeat_holds_todays_values(self):
        for change, ok in (({}, True), ({"edge_ip": "10.0.0.1"}, False), ({"interval": 5}, False), ({"pools": []}, False),
                           ({"smart_devices": ["nvme0"]}, False), ({"endpoint": "no-group"}, False)):
            doc = example()
            doc["heartbeat"] |= change
            with self.subTest(change=change):
                (self.assertEqual if ok else self.assertNotEqual)(errors(doc), [])
        doc = example()
        del doc["heartbeat"]["edge_ip"]
        self.assertEqual(errors(doc), [])


LAN = {"host_address": "192.0.2.10", "subnet": "192.0.2.0/24", "gateway": "192.0.2.1", "dhcp": "192.0.2.1", "dns": "192.0.2.1"}
BUDGET = {"mem_total_mib": 65536, "host_reserve_mib": 2048, "gpu_carveout_mib": 1024, "gpu_shared_mib": 8192}


def contained():
    """The example with a budget, a LAN, and its scratch container contained, probed and never backed up."""
    doc = example()
    doc |= {"memory_budget": dict(BUDGET), "lan": dict(LAN)}
    doc["backup_jobs"][0] |= {"exclude": "140"}
    g = guest(doc, "scratch")
    g |= {"contained": True, "lan_address": "192.0.2.50", "nameserver": "192.0.2.1", "backup": "none", "heartbeat_probe": True,
          "heartbeat_endpoint": "home_guest-scratch", "root_only": ["tun", "dev:/dev/dri/renderD128:gid=992"]}
    g["network"] = [{"name": "eth0", "bridge": "vmbr0", "ip": "dhcp", "mac": "BC:24:11:00:00:8C"}]
    return doc


class Contained(unittest.TestCase):
    def fails(self, edit, *words):
        doc = contained()
        edit(doc)
        text = "\n".join(f"{list(e.absolute_path)} {e.message}" for e in errors(doc))
        self.assertTrue(text, "the schema accepted it")
        for w in words:
            self.assertIn(w, text)

    def test_a_budget_a_lan_and_a_contained_probed_guest_pass(self):
        self.assertEqual([e.message for e in errors(contained())], [])

    def test_a_contained_guest_states_its_address_resolver_backup_and_mac(self):
        for key in ("lan_address", "nameserver", "backup"):
            with self.subTest(key=key):
                self.fails(lambda d, key=key: guest(d, "scratch").pop(key), key)
        self.fails(lambda d: guest(d, "scratch")["network"][0].pop("mac"), "mac")
        self.fails(lambda d: guest(d, "scratch")["network"][0].update(mac="bc:24:11:00:00:8c"))
        self.fails(lambda d: guest(d, "scratch").update(backup="weekly"))
        self.fails(lambda d: guest(d, "scratch").update(lan_address="192.0.2.999"))

    def test_a_contained_guest_has_exactly_one_nic(self):
        self.fails(lambda d: guest(d, "scratch")["network"].append({"name": "eth1", "bridge": "vmbr0", "mac": "BC:24:11:00:00:8D"}))
        self.fails(lambda d: guest(d, "scratch").pop("network"), "network")

    def test_lan_peers_are_names_on_a_contained_guest(self):
        doc = contained()
        guest(doc, "scratch")["lan_peers"] = ["db"]
        self.assertEqual([e.message for e in errors(doc)], [])
        for peers in ([], ["db", "db"], "db", [1]):
            with self.subTest(peers=peers):
                self.fails(lambda d, peers=peers: guest(d, "scratch").update(lan_peers=peers))
        self.fails(lambda d: guest(d, "db").update(lan_peers=["app"]), "contained")
        self.fails(lambda d: guest(d, "db").update(contained=False, lan_peers=["app"]), "contained")

    def test_a_probe_needs_an_endpoint(self):
        self.fails(lambda d: guest(d, "scratch").pop("heartbeat_endpoint"), "heartbeat_endpoint")

    def test_a_device_is_a_render_node_with_an_optional_gid(self):
        for item in ("dev:/dev/dri/renderD128", "dev:/dev/dri/renderD129:gid=104"):
            doc = contained()
            guest(doc, "scratch")["root_only"] = [item]
            self.assertEqual([e.message for e in errors(doc)], [], item)
        for item in ("dev:/dev/sda", "dev:/dev/dri/card0", "dev:/dev/dri/renderD128:gid=x", "dev:/dev/dri/../sda",
                     "dev:/dev/dri/renderD128:mode=0666"):
            with self.subTest(item=item):
                self.fails(lambda d, item=item: guest(d, "scratch").update(root_only=[item]))

    def test_the_budget_states_the_hosts_memory_and_reserve(self):
        for key in ("mem_total_mib", "host_reserve_mib"):
            self.fails(lambda d, key=key: d["memory_budget"].pop(key), key)
        self.fails(lambda d: d["memory_budget"].update(other=1))
        self.fails(lambda d: d["lan"].pop("dns"), "dns")


class CompatCheck(unittest.TestCase):
    """compat-check.py on a copy of the example with caller workflows, against a throwaway platform repository."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="compat-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.platform = self.tmp / "platform"
        self.platform.mkdir()
        (self.platform / "scripts").symlink_to(PLATFORM / "scripts")
        git(self.platform, "init", "-q")
        self.commits = {}
        for tag in ("v0.2.9", "v0.3.0", "v0.3.1", "v0.9.0", "v0.10.0", "v1.0.0"):
            (self.platform / "release").write_text(tag)
            git(self.platform, "add", "-A")
            git(self.platform, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", tag)
            git(self.platform, "-c", "user.name=t", "-c", "user.email=t@example.com", "tag", "-a", "-m", tag, tag)
            self.commits[tag] = git(self.platform, "rev-parse", "HEAD")
        self.config = self.tmp / "config"
        shutil.copytree(EXAMPLE, self.config, ignore=shutil.ignore_patterns(".github"))  # each case writes its own callers
        # The suite's own range, so the cases below do not move with this repository's compat.yml.
        self.compat = self.tmp / "compat.yml"
        self.compat.write_text('---\nplatform: ">=v0.3.0 <v1.0.0"\nci_platform: v0.3.0\n')

    def callers(self, commit, comment, ref=None, head=None):
        git(self.platform, "checkout", "-q", head or commit)
        wf = self.config / ".github/workflows"
        wf.mkdir(parents=True, exist_ok=True)
        tail = f"  # {comment}" if comment else ""
        (wf / "deploy.yml").write_text(
            "---\nname: deploy\non: workflow_dispatch\njobs:\n  deploy:\n"
            f"    uses: {REPO}/.github/workflows/platform-deploy.yml@{commit}{tail}\n    secrets: inherit\n")
        (wf / "ci.yml").write_text(
            "---\nname: ci\non: pull_request\njobs:\n  home-check:\n"
            f"    uses: {HOME_CALL}  # v0.1.0\n    with:\n      platform_repository: {REPO}\n"
            f"      platform_ref: {ref or commit}{tail}\n")

    def run_check(self, compat=None):
        return subprocess.run([sys.executable, str(CHECK), str(self.config), str(compat or self.compat), str(self.platform)],
                              env=child_env(), capture_output=True, text=True, check=False)

    def assert_result(self, r, rc, *words):
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, rc, out)
        for w in words:
            self.assertIn(w, out)

    def test_the_example_at_a_release_inside_the_range_passes(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        self.assert_result(self.run_check(), 0, "v0.3.0", "nodes/example.yml")

    def test_a_comment_naming_a_different_tag_than_its_commit_fails(self):
        self.callers(self.commits["v0.3.0"], "v0.3.1")
        self.assert_result(self.run_check(), 1, "v0.3.1", self.commits["v0.3.0"])

    def test_a_pin_without_a_version_comment_or_with_an_unknown_tag_fails(self):
        for comment in ("", "v0.3.7", "main"):
            with self.subTest(comment=comment):
                self.callers(self.commits["v0.3.0"], comment)
                self.assert_result(self.run_check(), 1, "deploy.yml")

    def test_a_platform_pin_outside_the_range_fails(self):
        for tag in ("v0.2.9", "v1.0.0"):
            with self.subTest(tag=tag):
                self.callers(self.commits[tag], tag)
                self.assert_result(self.run_check(), 1, tag, "outside")

    def test_callers_check_instance_refuses_fail(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0", ref=self.commits["v0.3.1"])
        self.assert_result(self.run_check(), 1, "ci.yml", "not at")

    def test_a_config_without_platform_callers_fails(self):
        self.assert_result(self.run_check(), 1, "no caller")

    def test_every_site_file_is_validated_and_named(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        doc = example()
        doc["guests"][0]["secrets"] = "other"
        broken = copy.deepcopy(doc)
        broken["colour"] = "blue"
        (self.config / "nodes/second.yml").write_text(yaml.safe_dump(broken))
        self.assert_result(self.run_check(), 1, "nodes/second.yml", "'colour' was unexpected", "'other'")
        (self.config / "nodes/second.yml").write_text("- not\n- a mapping\n")
        self.assert_result(self.run_check(), 1, "nodes/second.yml")

    def test_sites_checks_only_the_site_files_and_their_cross_references(self):
        sites = [sys.executable, str(CHECK), "--sites", str(self.config)]
        r = subprocess.run(sites, env=child_env(), capture_output=True, text=True, check=False)
        self.assert_result(r, 0, "nodes/example.yml")
        doc = example()
        doc["guests"][0]["root_only"] = ["bind:/srv/elsewhere:/srv"]
        (self.config / "nodes/example.yml").write_text(yaml.safe_dump(doc))
        r = subprocess.run(sites, env=child_env(), capture_output=True, text=True, check=False)
        self.assert_result(r, 1, "nodes/example.yml", "not under one of data_roots")

    def test_a_malformed_range_fails(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        compat = self.tmp / "compat.yml"
        for spec in ("~v0.3.0", ">=0.3.0", ""):
            with self.subTest(spec=spec):
                compat.write_text(yaml.safe_dump({"platform": spec}))
                self.assert_result(self.run_check(compat), 1, "platform:")


    def test_versions_compare_as_numbers(self):
        compat = self.tmp / "compat.yml"
        for spec, tag, rc in ((">=v0.9.0 <v1.0.0", "v0.10.0", 0), (">=v0.10.0", "v0.9.0", 1), ("<v0.10.0", "v0.9.0", 0)):
            with self.subTest(spec=spec, tag=tag):
                self.callers(self.commits[tag], tag)
                compat.write_text(yaml.safe_dump({"platform": spec}))
                self.assert_result(self.run_check(compat), rc, tag)

    def test_the_platform_checkout_is_at_the_pinned_commit(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0", head=self.commits["v0.3.1"])
        self.assert_result(self.run_check(), 1, "platform checkout", self.commits["v0.3.1"], self.commits["v0.3.0"])

    def test_newest_prints_the_highest_version_inside_the_range(self):
        def newest(spec, tags):
            return subprocess.run([sys.executable, str(CHECK), "--newest", spec], input="\n".join(tags) + "\n", env=child_env(),
                                  capture_output=True, text=True, check=False)
        tags = ["v0.9.12", "v1.0.0", "v0.10.0", "v0.2.9", "main", "v0.10", "v0.10.1-rc1", "v0.3.0"]
        for spec, want in ((">=v0.3.0 <v1.0.0", "v0.10.0"), (">=v0.3.0 <v0.10.0", "v0.9.12"), ("==v0.3.0", "v0.3.0"), (">=v0.3.0", "v1.0.0")):
            with self.subTest(spec=spec):
                r = newest(spec, tags)
                self.assertEqual((r.returncode, r.stdout), (0, want + "\n"), r.stderr)
        for spec, given in ((">v1.0.0", tags), (">=v0.3.0 <v1.0.0", []), ("", tags), ("~v0.3.0", tags), (">=0.3.0", tags)):
            with self.subTest(spec=spec, given=given):
                r = newest(spec, given)
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
                self.assertIn("inside", r.stderr)

    def site(self, doc, name="example.yml"):
        (self.config / "nodes" / name).write_text(yaml.safe_dump(doc))

    def test_cross_references_fail_naming_file_and_key(self):
        cluster = example()
        hb, arc = cluster.pop("heartbeat"), cluster.pop("arc_max_mib")
        cluster.pop("host")
        cluster |= {"kind": "cluster", "state_host": "pve-a",
                    "members": [{"name": "pve-a", "heartbeat": hb, "arc_max_mib": arc}, {"name": "pve-b", "heartbeat": hb, "arc_max_mib": arc}]}
        for g in cluster["guests"]:
            g["member"] = "pve-a"

        def change(doc, fn):
            doc = copy.deepcopy(doc)
            fn(doc)
            return doc

        cases = [
            (change(example(), lambda d: guest(d, "app").update(name="db")), "guests/3/name", "'db'"),
            (change(example(), lambda d: guest(d, "app").update(vmid=101)), "guests/3/vmid", "101"),
            (change(example(), lambda d: d["templates"][0].update(vmid=105)), "guests/1/vmid", "105"),
            (change(cluster, lambda d: d["members"][1].update(name="pve-a")), "members/1/name", "'pve-a'"),
            (change(cluster, lambda d: d.update(state_host="pve-c")), "state_host", "'pve-c'"),
            (change(cluster, lambda d: d["guests"][2].update(member="pve-c")), "guests/2/member", "'pve-c'"),
            (change(example(), lambda d: d["templates"].append({"name": "tpl-x", "vmid": 9001, "existing": False,
                                                                 "image": "nope.img"})), "templates/1/image", "'nope.img'"),
            (change(example(), lambda d: d["templates"].append(
                {"name": "tpl-x", "vmid": 9001, "existing": False, "image": d["images"][1]["name"]})), "templates/1/image", "iso"),
            (change(example(), lambda d: guest(d, "app").update(template="tpl-none")), "guests/3/template", "'tpl-none'"),
            (change(example(), lambda d: guest(d, "app").update(template=d["images"][1]["name"])), "guests/3/template", "templates"),
            (change(example(), lambda d: guest(d, "db").update(template="tpl-debian13")), "guests/0/template", "vztmpl"),
            (change(example(), lambda d: guest(d, "db").update(template=d["images"][0]["name"])), "guests/0/template", "vztmpl"),
            (change(example(), lambda d: d.update(site="other")), "site", "'other'"),
        ]
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        for doc, path, word in cases:
            with self.subTest(path=path, word=word):
                self.site(doc)
                self.assert_result(self.run_check(), 1, f"nodes/example.yml: {path}: ", word)
        self.site(cluster)
        self.assert_result(self.run_check(), 0, "nodes/example.yml")

    def test_the_memory_budget_counts_every_guest_that_exists(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        doc = contained()
        self.site(doc)
        self.assert_result(self.run_check(), 0, "nodes/example.yml")
        used = sum(g["memory"] for g in doc["guests"] if g.get("state") != "down") + doc["arc_max_mib"] + 2048 + 8192
        doc["memory_budget"]["mem_total_mib"] = used - 1
        self.site(doc)
        self.assert_result(self.run_check(), 1, "nodes/example.yml: memory_budget: ", f"= {used} MiB, over mem_total_mib {used - 1}")
        guest(doc, "scratch")["state"] = "down"  # a guest set down does not exist
        self.site(doc)
        self.assert_result(self.run_check(), 0)
        doc = contained()
        guest(doc, "app").pop("memory")
        self.site(doc)
        self.assert_result(self.run_check(), 1, "nodes/example.yml: guests/", "states its memory")

    def test_a_contained_guests_address_and_backup_are_checked_against_the_site(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        cases = [
            (lambda d: guest(d, "scratch").update(lan_address="198.51.100.5"), "lan_address", "not a host address of lan.subnet"),
            (lambda d: guest(d, "scratch").update(lan_address="192.0.2.10"), "lan_address", "the host's address"),
            (lambda d: guest(d, "scratch").update(lan_address="192.0.2.1"), "lan_address", "address"),
            (lambda d: guest(d, "scratch").update(lan_address="192.0.2.255"), "lan_address", "not a host address"),
            (lambda d: d["backup_jobs"][0].pop("exclude"), "backup", "none, but backup_jobs pve-setup-guests"),
            (lambda d: guest(d, "scratch").update(backup="daily"), "backup", "daily, but 0 backup_jobs entries"),
            (lambda d: d.pop("lan"), "contained", "needs the site's lan"),
        ]
        for edit, key, word in cases:
            with self.subTest(word=word):
                doc = contained()
                edit(doc)
                self.site(doc)
                self.assert_result(self.run_check(), 1, "nodes/example.yml: guests/", f"/{key}: ", word)
        doc = contained()
        guest(doc, "scratch")["backup"] = "daily"
        doc["backup_jobs"].append({"id": "scratch-daily", "schedule": "02:30", "storage": "local", "vmid": "140", "mode": "snapshot"})
        self.site(doc)
        self.assert_result(self.run_check(), 0)

    def test_a_named_lan_peer_is_a_guest_that_is_not_contained_with_a_free_address(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")

        def named(peer="db", address="192.0.2.52"):
            doc = contained()
            guest(doc, "scratch")["lan_peers"] = [peer]
            guest(doc, "db")["lan_address"] = address
            return doc

        self.site(named())
        self.assert_result(self.run_check(), 0, "nodes/example.yml")
        unaddressed = named()
        del guest(unaddressed, "db")["lan_address"]
        cases = [
            (named(peer="nobody"), "lan_peers", "is not a guest of the site"),
            (unaddressed, "lan_peers", "states no lan_address"),
            (named(peer="scratch"), "lan_peers", "is contained"),
            (named(address="198.51.100.5"), "lan_address", "not a host address of lan.subnet"),
            (named(address="192.0.2.255"), "lan_address", "not a host address"),
            (named(address="192.0.2.10"), "lan_address", "the host's address"),
            (named(address="192.0.2.1"), "lan_address", "address"),
            (named(address="192.0.2.50"), "lan_address", "address"),
        ]
        twice = named()
        guest(twice, "scratch")["lan_peers"] = ["db", "app"]
        guest(twice, "app")["lan_address"] = "192.0.2.52"
        cases.append((twice, "lan_address", "'s address"))
        for doc, key, word in cases:
            with self.subTest(word=word, key=key):
                self.site(doc)
                self.assert_result(self.run_check(), 1, "nodes/example.yml: guests/", f"/{key}: ", word)

    def test_a_probed_vm_needs_its_agent(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        doc = contained()
        guest(doc, "backup").update(heartbeat_probe=True, heartbeat_endpoint="home_guest-backup")
        guest(doc, "backup").setdefault("options", {})["agent"] = False
        self.site(doc)
        self.assert_result(self.run_check(), 1, "/heartbeat_probe: ", "options.agent")

    def test_compat_checks_own_host_path_rules_refuse_the_floor_and_its_ancestors(self):
        spec = importlib.util.spec_from_file_location("compat_check", CHECK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for roots, extra, where in ((["/var"], {}, "data_roots/0"), (["/var/lib"], {}, "data_roots/0"),
                                    (["/tank", "/var/lib/vz"], {}, "data_roots/1"),
                                    (["/var"], {"bind": "bind:/var:/x"}, "guests/0/root_only/2"),
                                    (["/var"], {"dir": "/var"}, "storage/2/path")):
            doc = example() | {"data_roots": roots}
            if "bind" in extra:
                guest(doc, "db")["root_only"].append(extra["bind"])
            if "dir" in extra:
                doc["storage"].append({"storage": "v", "type": "dir", "path": extra["dir"]})
            with self.subTest(roots=roots, extra=extra):
                self.assertIn(where, [w for w, _ in module.host_path_problems(doc)])

    def test_host_paths_come_only_from_data_roots(self):
        def change(fn):
            doc = example()
            fn(doc)
            return doc

        def add_storage(entry):
            return change(lambda d: d["storage"].append(entry))

        nas = {"storage": "nas", "type": "nfs", "server": "192.0.2.10", "export": "/export/pve"}
        cases = [
            (add_storage({"storage": "srv", "type": "dir", "path": "/srv/pve"}), "storage/2/path", "'/srv/pve' is not under one of data_roots"),
            (add_storage({"storage": "t2", "type": "dir", "path": "/tank2/pve"}), "storage/2/path", "data_roots"),
            (change(lambda d: guest(d, "db")["root_only"].append("bind:/srv/media:/srv/media")), "guests/0/root_only/2",
             "'/srv/media' is not under one of data_roots"),
            (change(lambda d: guest(d, "db")["root_only"].append("bind:/mnt/database:/m")), "guests/0/root_only/2", "data_roots"),
            (add_storage(nas | {"path": "/mnt/pve/other"}), "storage/2/path", "/mnt/pve/nas"),
            (change(lambda d: d.pop("data_roots")), "storage/1/path", "data_roots"),
            (change(lambda d: d.update(data_roots=["/var"])), "data_roots/0", "'/var'"),
            (change(lambda d: d.update(data_roots=["/var/lib"])), "data_roots/0", "'/var/lib'"),
            (change(lambda d: d.update(data_roots=["/var"]) or guest(d, "db")["root_only"].append("bind:/var:/x")),
             "guests/0/root_only/2", "bind:/var:/x"),
        ]
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        for doc, path, word in cases:
            with self.subTest(path=path, word=word):
                self.site(doc)
                self.assert_result(self.run_check(), 1, f"nodes/example.yml: {path}: ", word)
        roots = example()["data_roots"]
        fine = example()
        fine["storage"] += [{"storage": "root", "type": "dir", "path": roots[0]}, nas, nas | {"storage": "nas2", "path": "/mnt/pve/nas2"}]
        fine["guests"][0]["root_only"].append(f"bind:{roots[1]}:/m")
        self.site(fine)
        self.assert_result(self.run_check(), 0, "nodes/example.yml")

    def test_nodes_holds_site_files_only(self):
        self.callers(self.commits["v0.3.0"], "v0.3.0")
        for name, make in (("example.yaml", lambda p: p.write_text("site: example\n")), (".keep", lambda p: p.write_text("")),
                           ("extra", lambda p: p.mkdir())):
            with self.subTest(name=name):
                make(self.config / "nodes" / name)
                self.assert_result(self.run_check(), 1, f"nodes/{name}")
                (self.config / "nodes" / name).rmdir() if name == "extra" else (self.config / "nodes" / name).unlink()
        self.assert_result(self.run_check(), 0)


class NodeLayout(unittest.TestCase):
    """The example as "A new node" has an owner write it: site example on host pve, its secrets, groups and tags."""

    def hosts(self, group):
        children = yaml.safe_load((EXAMPLE / "inventory/hosts.yml").read_text())["all"]["children"]
        return set((children.get(group) or {}).get("hosts") or {})

    def test_the_platform_checks_one_node_and_finds_no_problem(self):
        r = subprocess.run([sys.executable, str(PLATFORM / "scripts/check_instance.py"), "nodes"], capture_output=True, text=True,
                           env=child_env({"PLATFORM_INSTANCE_DIR": str(EXAMPLE)}), cwd=PLATFORM, check=False)
        self.assertEqual((r.returncode, r.stdout.splitlines()[-1:]), (0, ["nodes: 1 checked; 0 problems"]), r.stdout + r.stderr)

    def test_the_node_has_its_ci_key_file(self):
        """Not yet its heartbeat file: the platform's init-secrets suite at ci_platform runs on an example without one."""
        held = {f.relative_to(EXAMPLE / "secrets/nodes").as_posix() for f in (EXAMPLE / "secrets/nodes").rglob("*.sops.yaml")}
        self.assertEqual(held, {"example/ci-authkey.sops.yaml"})

    def test_the_host_is_in_proxmox_hosts_and_each_configured_guest_in_guests(self):
        site = example()
        self.assertEqual(self.hosts("proxmox_hosts"), {site["host"]})
        self.assertEqual(self.hosts("guests"), {g["name"] for g in site["guests"] if g.get("configure", True)})

    def test_one_guest_is_set_up(self):
        self.assertEqual([g["state"] for g in example()["guests"] if "state" in g], ["up"])

    def test_the_policy_owns_the_site_tag_and_its_ci_tag(self):
        owners = json.loads(hujson2json.strip((EXAMPLE / "policy/policy.hujson").read_text()))["tagOwners"]
        for tag in ("tag:example", "tag:ci-example"):
            self.assertIn(tag, owners)


if __name__ == "__main__":
    unittest.main()
