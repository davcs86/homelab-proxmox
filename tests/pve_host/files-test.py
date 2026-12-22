#!/usr/bin/env python3
"""The files roles/pve_host writes on a Proxmox host: the heartbeat script's checks (today's pve-heartbeat, unchanged, for
each pool and device), the rendered heartbeat and backup files for examples/instance-home (the heartbeat units byte for
byte as pve-setup.py rendered them, homelab-edge 4791b9b), the config backup script end to end with a real age, and the
filter that turns site-file options into pvesh arguments. Needs the platform checked out beside this repository."""
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import caller_path, child_env  # noqa: E402

ROLE = ROOT / "roles/pve_host"
HEARTBEAT = ROLE / "files/pve-heartbeat"
BACKUP = ROLE / "files/pve-config-backup"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
INSTANCE = ROOT / "examples/instance-home"
RUNTIME = {"pve_site": "example", "edge_secrets": {"gatus_heartbeat_pve_token": "example-pve-heartbeat-token"},
           "sops_owner_recipient": "fixture-owner", "proxmox_host_addresses": {"pve": "100.64.0.20"}}  # as the workflow passes them
ITEM = re.compile(r"\{\{\s*item\.(\w+)\s*\}\}")
TEMPLATE_FILES = ("heartbeat.yml", "backup.yml")


class HeartbeatScript(unittest.TestCase):
    """files/pve-heartbeat with fake zpool, smartctl and curl; its absolute paths rewritten under a temporary root."""

    def run_script(self, healthy=True, caps=None, smart=None, flag=False, pools=("rpool",), devices=("/dev/nvme0",)):
        caps = caps if caps is not None else {"rpool": "40%"}
        smart = smart or {}
        with tempfile.TemporaryDirectory() as d:
            root, bins = Path(d, "root"), Path(d, "bin")
            (root / "etc").mkdir(parents=True)
            bins.mkdir()
            text = HEARTBEAT.read_text()
            for p in ("/etc/pve-heartbeat", "/var/lib/homelab"):
                self.assertIn(p, text)
                text = text.replace(p, f"{root}{p}")
            Path(d, "hb.sh").write_text(text)
            (root / "etc/pve-heartbeat.env").write_text(
                "STATUS_HOST=status.example\nENDPOINT=home_proxmox-heartbeat\n"
                f"POOLS=({' '.join(pools)})\nSMART_DEVICES=({' '.join(devices)})\n")
            if flag:
                (root / "var/lib/homelab").mkdir(parents=True)
                (root / "var/lib/homelab/root-access-changed").write_text("sshd.port\n")
            Path(d, "caps.json").write_text(json.dumps(caps))
            Path(d, "smart.json").write_text(json.dumps(smart))
            fakes = {
                "zpool": f"""#!/usr/bin/env python3
import json, sys
if sys.argv[1:3] == ["status", "-x"]:
    print({'"all pools are healthy"' if healthy else '"pool: rpool state: DEGRADED"'})
elif sys.argv[1:5] == ["list", "-H", "-o", "capacity"]:
    cap = json.load(open("{d}/caps.json")).get(sys.argv[5])
    sys.exit(1) if cap is None else print(cap)
else:
    sys.exit(2)
""",
                "smartctl": f"""#!/usr/bin/env python3
import json, sys
assert sys.argv[1] == "-H"
ok = json.load(open("{d}/smart.json")).get(sys.argv[2], True)
print("SMART overall-health self-assessment test result: " + ("PASSED" if ok else "FAILED!"))
""",
                "curl": f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {d}/curl.args\n",
            }
            for name, body in fakes.items():
                (bins / name).write_text(body)
                (bins / name).chmod(0o755)
            r = subprocess.run(["bash", str(Path(d, "hb.sh"))], env=child_env({"PATH": f"{bins}:{caller_path()}"}),
                               capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)
            args = Path(d, "curl.args").read_text().splitlines()
        self.assertIn("https://status.example/api/v1/endpoints/home_proxmox-heartbeat/external", args)
        self.assertIn(f"{root}/etc/pve-heartbeat.curl", args)  # -K: the token never reaches argv
        query = [args[i + 1] for i, a in enumerate(args) if a == "--url-query"]
        return query

    def test_all_fine(self):
        self.assertEqual(self.run_script(), ["success=true"])

    def test_capacity_85_is_full_and_84_is_not(self):
        self.assertEqual(self.run_script(caps={"rpool": "85%"}), ["success=false", "error=pool-full"])
        self.assertEqual(self.run_script(caps={"rpool": "84%"}), ["success=true"])

    def test_unreadable_pool(self):
        self.assertEqual(self.run_script(caps={}), ["success=false", "error=pool-unreadable"])

    def test_smart_fail(self):
        self.assertEqual(self.run_script(smart={"/dev/nvme0": False}), ["success=false", "error=smart"])

    def test_unhealthy_pool(self):
        self.assertEqual(self.run_script(healthy=False), ["success=false", "error=zpool"])

    def test_every_pool_and_device_is_checked(self):
        two = {"pools": ("rpool", "tank"), "devices": ("/dev/nvme0", "/dev/sda")}
        self.assertEqual(self.run_script(caps={"rpool": "10%", "tank": "90%"}, **two), ["success=false", "error=pool-full"])
        self.assertEqual(self.run_script(caps={"rpool": "10%"}, **two), ["success=false", "error=pool-unreadable"])
        self.assertEqual(self.run_script(caps={"rpool": "10%", "tank": "10%"}, smart={"/dev/sda": False}, **two),
                         ["success=false", "error=smart"])

    def test_reasons_in_todays_order(self):
        got = self.run_script(healthy=False, caps={"rpool": "99%"}, smart={"/dev/nvme0": False}, flag=True)
        self.assertEqual(got, ["success=false", "error=zpool smart pool-full root-access-changed"])


def template_tasks(name):
    """(src, dest, mode, no_log) of every template task in tasks/<name>, loops unrolled."""
    out = []
    for task in yaml.safe_load((ROLE / "tasks" / name).read_text()):
        args = task.get("ansible.builtin.template")
        if not args:
            continue
        for item in task.get("loop") or [{}]:
            field = {k: ITEM.sub(lambda m, i=item: str(i[m[1]]), str(v)) for k, v in args.items()}
            out.append((field["src"], field["dest"], field["mode"], task.get("no_log") is True))
    return out


def render(site_edit=None):
    """Renders every template task of heartbeat.yml and backup.yml as the example's host pve; {dest: (bytes, mode)}."""
    with tempfile.TemporaryDirectory() as d:
        instance = Path(d, "instance")
        shutil.copytree(INSTANCE, instance, ignore=shutil.ignore_patterns("secrets"))
        if site_edit:
            site = instance / "nodes/example.yml"
            doc = yaml.safe_load(site.read_text())
            site_edit(doc)
            site.write_text(yaml.safe_dump(doc))
        root, items, tasks = Path(d, "root"), [], [t for f in TEMPLATE_FILES for t in template_tasks(f)]
        for src, dest, mode, _ in tasks:
            Path(root, dest.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
            items.append({"src": src, "dest": str(root) + dest, "mode": mode})
        probe = Path(d, "roles/probe")
        (probe / "tasks").mkdir(parents=True)
        for part in ("defaults", "templates", "filter_plugins"):
            (probe / part).symlink_to(ROLE / part)
        (probe / "tasks/main.yml").write_text(yaml.safe_dump([{"ansible.builtin.template": {
            "src": "{{ item.src }}", "dest": "{{ item.dest }}", "mode": "{{ item.mode }}"}, "loop": items}]))
        Path(d, "hosts.yml").write_text(yaml.safe_dump({"all": {"hosts": {"pve": {"ansible_connection": "local"}}}}))
        Path(d, "play.yml").write_text(yaml.safe_dump([{"hosts": "pve", "gather_facts": False, "roles": ["probe"]}]))
        Path(d, "extra.json").write_text(json.dumps({**RUNTIME, "instance_dir": str(instance)}))
        r = subprocess.run(["ansible-playbook", "-i", str(instance / "inventory/hosts.yml"), "-i", "hosts.yml", "play.yml",
                            "-e", "@extra.json"], cwd=d,  # the role's filter plugin is loaded: no .pyc beside it
                           env=child_env({"ANSIBLE_ROLES_PATH": str(Path(d, "roles")), "PYTHONDONTWRITEBYTECODE": "1"}),
                           capture_output=True, text=True, check=False)
        if r.returncode:
            raise AssertionError(r.stdout[-3000:] + r.stderr[-2000:])
        return {dest: (Path(root, dest.lstrip("/")).read_bytes(), f"{Path(root, dest.lstrip('/')).stat().st_mode & 0o7777:04o}")
                for _, dest, _, _ in tasks}


def fixture(case):
    modes = dict(line.split()[::-1] for line in (FIXTURES / case / "MODES").read_text().splitlines())
    return {dest: ((FIXTURES / case / dest.lstrip("/")).read_bytes(), mode) for dest, mode in modes.items()}


class Rendered(unittest.TestCase):
    def test_the_role_runs_them(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
        imported = [t.get("ansible.builtin.import_tasks") for t in main]
        for name in TEMPLATE_FILES:
            self.assertIn(name, imported)

    def test_the_example_renders_the_expected_files(self):
        self.assertEqual(render(), fixture("example"))

    def test_without_an_edge_address_the_curl_file_has_no_resolve_line(self):
        def drop(doc):
            del doc["heartbeat"]["edge_ip"]
        got = render(drop)["/etc/pve-heartbeat.curl"]
        self.assertEqual(got, (b'header = "Authorization: Bearer example-pve-heartbeat-token"\n', "0600"))

    def test_a_cluster_member_renders_its_own_heartbeat(self):
        def cluster(doc):
            hb = dict(doc.pop("heartbeat"), endpoint="home_other-heartbeat", pools=["rpool", "tank"])
            doc.pop("host")
            doc.update(kind="cluster", state_host="other", members=[{"name": "other", "heartbeat": hb},
                                                                    {"name": "pve", "heartbeat": dict(hb, endpoint="home_pve-heartbeat")}])
            for g in doc["guests"]:
                g["member"] = "pve"
        env = render(cluster)["/etc/pve-heartbeat.env"][0].decode()
        self.assertIn("ENDPOINT=home_pve-heartbeat\n", env)
        self.assertIn("POOLS=(rpool tank)\n", env)

    def test_the_env_file_lists_the_guests_that_name_an_endpoint(self):
        def named(doc):
            doc["guests"][0]["heartbeat_endpoint"] = "home_guest-db"
        self.assertIn("GUESTS=(db:lxc:101:home_guest-db:0)\n", render(named)["/etc/pve-heartbeat.env"][0].decode())

    def test_only_the_token_file_is_secret_and_it_is_never_logged(self):
        secret = [dest for f in TEMPLATE_FILES for _, dest, _, no_log in template_tasks(f) if no_log]
        self.assertEqual(secret, ["/etc/pve-heartbeat.curl"])

    def test_the_script_and_files_keep_todays_names(self):
        tasks = yaml.safe_load((ROLE / "tasks/heartbeat.yml").read_text())
        copies = [t["ansible.builtin.copy"] for t in tasks if "ansible.builtin.copy" in t]
        self.assertIn({"src": "pve-heartbeat", "dest": "/usr/local/sbin/pve-heartbeat", "mode": "0750"}, copies)


class OldBackupUnits(unittest.TestCase):
    def test_pve_setups_units_are_stopped_and_removed(self):
        tasks = yaml.safe_load((ROLE / "tasks/backup.yml").read_text())
        removed = [t["loop"] for t in tasks if t.get("ansible.builtin.file", {}).get("state") == "absent"]
        self.assertEqual(removed, [["/etc/systemd/system/pve-config-backup.service",
                                    "/etc/systemd/system/pve-config-backup.timer"]])
        stops = [t["ansible.builtin.systemd_service"] for t in tasks if "ansible.builtin.systemd_service" in t]
        self.assertIn({"name": "pve-config-backup.timer", "state": "stopped", "enabled": False}, stops)


def load_backup():
    loader = importlib.machinery.SourceFileLoader("pve_config_backup", str(BACKUP))
    spec = importlib.util.spec_from_loader("pve_config_backup", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ConfigBackup(unittest.TestCase):
    """The backup script with its paths pointed into a temporary tree and a throwaway age key made here."""

    def test_it_runs_as_root_isolated(self):
        self.assertEqual(BACKUP.read_text().splitlines()[0], "#!/usr/bin/python3 -I")

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        key = self.d / "key.txt"
        subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
        recipient = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout
        self.key = key
        etc = self.d / "etc"
        (etc / "pve/priv").mkdir(parents=True)
        (etc / "pve/.version").write_text("virtual")
        (etc / "pve/storage.cfg").write_text("dir: local\n")
        (etc / "pve/priv/token.cfg").write_text("secret\n")
        (etc / "pve/local").symlink_to(etc / "pve/priv")
        (etc / "hosts").write_text("127.0.0.1 localhost\n")
        (etc / "recipients").write_text(recipient)
        db = self.d / "config.db"
        import sqlite3
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tree (name TEXT)")
        con.execute("INSERT INTO tree VALUES ('storage.cfg')")
        con.commit()
        con.close()
        m = load_backup()
        m.RECIPIENTS, m.DEST, m.CLUSTER_DB = str(etc / "recipients"), str(self.d / "backups"), str(db)
        m.FILES, m.DIRS, m.PMXCFS = [str(etc / "hosts"), str(etc / "missing")], [], str(etc / "pve")
        self.m = m

    def members(self, path):
        plain = self.d / "plain.tgz"
        subprocess.run(["age", "-d", "-i", str(self.key), "-o", str(plain), str(path)], check=True)
        with tarfile.open(plain) as tar:
            names = tar.getnames()
            db = tar.extractfile([n for n in names if n.endswith("config.db")][0]).read()
        plain.unlink()
        return names, db

    def test_an_encrypted_archive_of_host_files_pmxcfs_and_the_cluster_database(self):
        self.m.main()
        (archive,) = list((self.d / "backups").iterdir())
        self.assertRegex(archive.name, r"^pve-config-[\w.-]+-\d{8}T\d{6}Z\.tar\.gz\.age$")
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.d / "backups").stat().st_mode), 0o700)
        self.assertTrue(archive.read_bytes().startswith(b"age-encryption.org/v1"))
        names, db = self.members(archive)
        etc = str(self.d / "etc")
        self.assertEqual(sorted(names), sorted(["files" + etc + "/hosts", "files" + etc + "/pve/storage.cfg",
                                                "files" + etc + "/pve/priv/token.cfg", "files" + str(self.d / "config.db")]))
        self.assertTrue(db.startswith(b"SQLite format 3"))

    def test_it_keeps_the_newest_and_leaves_no_plaintext(self):
        dest = self.d / "backups"
        dest.mkdir(mode=0o700)
        node = os.uname().nodename
        old = [dest / f"pve-config-{node}-2026010{i}T000000Z.tar.gz.age" for i in range(1, 9)]
        for p in old:
            p.write_bytes(b"age-encryption.org/v1\n")
        (dest / "unrelated.txt").write_text("x")
        self.m.main()
        kept = sorted(p.name for p in dest.iterdir())
        self.assertEqual(len(kept), self.m.KEEP + 1)
        self.assertNotIn(old[0].name, kept)
        self.assertIn("unrelated.txt", kept)
        self.assertEqual([p for p in kept if not p.endswith(".age") and p != "unrelated.txt"], [])

    def test_without_a_recipient_it_writes_nothing_and_fails(self):
        Path(self.m.RECIPIENTS).write_text("")
        with self.assertRaises(SystemExit) as e:
            self.m.main()
        self.assertNotEqual(e.exception.code, 0)
        self.assertEqual(list((self.d / "backups").glob("*")) if (self.d / "backups").exists() else [], [])


def load_filters():
    spec = importlib.util.spec_from_file_location("pve_host_filters", ROLE / "filter_plugins/pve_host.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FilterModule().filters()


class GuestHeartbeats(unittest.TestCase):
    """files/pve-heartbeat with GUESTS: after the host's own push, one push a guest that is on this node, with the guest's
    own token file; fake pct, qm and curl, the script's absolute paths rewritten under a temporary root."""

    def run_script(self, guests, power=None, answers=None, here=None, failing=(), said=None, fw="Status: enabled/running",
                   chains=()):
        power, answers = power or {}, answers or {}
        with tempfile.TemporaryDirectory() as d:
            root, bins = Path(d, "root"), Path(d, "bin")
            (root / "etc/pve-heartbeat.d").mkdir(parents=True)
            bins.mkdir()
            text = HEARTBEAT.read_text()
            for p in ("/etc/pve-heartbeat", "/var/lib/homelab"):
                self.assertIn(p, text)
                text = text.replace(p, f"{root}{p}")
            Path(d, "hb.sh").write_text(text)
            (root / "etc/pve-heartbeat.env").write_text(
                "STATUS_HOST=status.example\nENDPOINT=home_proxmox-heartbeat\nPOOLS=(rpool)\nSMART_DEVICES=(/dev/nvme0)\n"
                f"GUESTS=({' '.join(guests)})\n")
            gone = [] if here is None else [g.split(":")[2] for g in guests if g.split(":")[2] not in here]
            Path(d, "state.json").write_text(json.dumps({"power": power, "answers": answers, "failing": list(failing), "gone": gone,
                                                        "said": said or {}, "fw": fw, "chains": list(chains)}))
            tool = f"""#!/usr/bin/env python3
import json, sys
s = json.load(open("{d}/state.json"))
open("{d}/calls", "a").write(" ".join([sys.argv[0].rsplit("/", 1)[1], *sys.argv[1:]]) + "\\n")
vmid = sys.argv[3] if sys.argv[1] == "guest" else sys.argv[2]
if sys.argv[1] == "status":
    if vmid in s["gone"]:
        sys.exit("Configuration file 'nodes/pve/x/" + vmid + ".conf' does not exist")
    print("status: " + s["power"].get(vmid, "running"))
elif sys.argv[-1] == "/run/homelab/heartbeat":
    if vmid not in s["said"]:
        sys.exit("cat: /run/homelab/heartbeat: No such file or directory")
    text = s["said"][vmid] + "\\n"
    print(json.dumps({{"exitcode": 0, "exited": 1, "out-data": text}}, indent=3) if sys.argv[1] == "guest" else text, end="")
else:
    sys.exit(0 if s["answers"].get(vmid, True) else 1)
"""
            firewall = f"""#!/usr/bin/env python3
import json, sys
s = json.load(open("{d}/state.json"))
open("{d}/calls", "a").write(" ".join([sys.argv[0].rsplit("/", 1)[1], *sys.argv[1:]]) + "\\n")
if sys.argv[1:] == ["status"]:
    print(s["fw"])
elif sys.argv[1] == "-S" and len(sys.argv) == 3:
    sys.exit(0 if sys.argv[2] in s["chains"] else 1)
else:
    sys.exit(2)
"""
            fakes = {"zpool": "#!/bin/sh\ncase \"$1\" in status) echo 'all pools are healthy';; list) echo 40%;; esac\n",
                     "smartctl": "#!/bin/sh\necho PASSED\n", "pct": tool, "qm": tool, "pve-firewall": firewall, "iptables": firewall,
                     "curl": f"""#!/usr/bin/env python3
import json, sys
open("{d}/curl.calls", "a").write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(22 if any(f in sys.argv[-1] for f in json.load(open("{d}/state.json"))["failing"]) else 0)
"""}
            for name, body in fakes.items():
                (bins / name).write_text(body)
                (bins / name).chmod(0o755)
            r = subprocess.run(["bash", str(Path(d, "hb.sh"))], env=child_env({"PATH": f"{bins}:{caller_path()}"}),
                               capture_output=True, text=True, check=False)
            pushes = []
            for line in Path(d, "curl.calls").read_text().splitlines():
                args = json.loads(line)
                pushes.append((args[-1].rsplit("/endpoints/", 1)[1].removesuffix("/external"),
                               args[args.index("-K") + 1].removeprefix(str(root)),
                               [args[i + 1] for i, a in enumerate(args) if a == "--url-query"]))
            calls = Path(d, "calls").read_text().splitlines() if Path(d, "calls").exists() else []
        return r.returncode, pushes, calls

    HOST = ("home_proxmox-heartbeat", "/etc/pve-heartbeat.curl", ["success=true"])

    def test_without_guests_only_the_host_is_pushed(self):
        self.assertEqual(self.run_script([]), (0, [self.HOST], []))

    def test_a_running_guest_that_answers_is_up_with_its_own_token_file(self):
        rc, pushes, calls = self.run_script(["db:lxc:101:home_guest-db:0", "app:vm:102:home_guest-app:1"])
        self.assertEqual(rc, 0)
        self.assertEqual(pushes, [self.HOST, ("home_guest-db", "/etc/pve-heartbeat.d/db.curl", ["success=true"]),
                                  ("home_guest-app", "/etc/pve-heartbeat.d/app.curl", ["success=true"])])
        self.assertEqual(calls, ["pct status 101", "pct exec 101 -- true", "qm status 102", "qm guest cmd 102 ping"])

    def test_a_stopped_guest_and_one_that_does_not_answer_are_down_with_the_reason(self):
        _, pushes, calls = self.run_script(["db:lxc:101:home_guest-db:0", "app:vm:102:home_guest-app:1"],
                                           power={"101": "stopped"}, answers={"102": False})
        self.assertEqual(pushes[1:], [("home_guest-db", "/etc/pve-heartbeat.d/db.curl", ["success=false", "error=stopped"]),
                                      ("home_guest-app", "/etc/pve-heartbeat.d/app.curl", ["success=false", "error=no-answer"])])
        self.assertNotIn("pct exec 101 -- true", calls)  # a stopped guest is not asked

    def test_a_vm_without_the_agent_is_up_while_it_runs(self):
        _, pushes, calls = self.run_script(["backup:vm:105:home_guest-backup:0"])
        self.assertEqual(pushes[1], ("home_guest-backup", "/etc/pve-heartbeat.d/backup.curl", ["success=true"]))
        self.assertEqual(calls, ["qm status 105"])

    def test_a_guest_that_is_not_on_this_node_is_not_pushed(self):
        """A cluster's other member holds it, or it is gone: silence is what alerts."""
        rc, pushes, calls = self.run_script(["db:lxc:101:home_guest-db:0", "app:vm:102:home_guest-app:1"], here={"102"})
        self.assertEqual((rc, [p[0] for p in pushes]), (0, ["home_proxmox-heartbeat", "home_guest-app"]))
        self.assertEqual(calls, ["pct status 101", "qm status 102", "qm guest cmd 102 ping"])

    def test_a_failed_push_fails_the_run_and_the_others_are_still_pushed(self):
        rc, pushes, _ = self.run_script(["db:lxc:101:home_guest-db:0", "app:vm:102:home_guest-app:1"], failing=["home_guest-db"])
        self.assertNotEqual(rc, 0)
        self.assertEqual([p[0] for p in pushes], ["home_proxmox-heartbeat", "home_guest-db", "home_guest-app"])
        rc, pushes, _ = self.run_script(["db:lxc:101:home_guest-db:0"], failing=["home_proxmox-heartbeat"])
        self.assertNotEqual(rc, 0)
        self.assertEqual([p[0] for p in pushes], ["home_proxmox-heartbeat", "home_guest-db"])


class GuestProbes(GuestHeartbeats):
    """A probed guest's own verdict is pushed, in one shape only; a contained guest is down unless the firewall runs and
    holds its NIC's chain. Both only for a guest that runs and answers."""
    LLM, AGENT = "llm:lxc:106:home_guest-llm:0:1:1", "agent:vm:107:home_guest-agent:1:1:1"
    CHAINS = ("veth106i0-OUT", "tap107i0-OUT")

    def pushed(self, **kw):
        kw.setdefault("chains", self.CHAINS)
        return [p[2] for p in self.run_script([self.LLM, self.AGENT], **kw)[1][1:]]

    def now(self, cause="ok", ago=0):
        return f"{int(time.time()) - ago} {cause}"

    def test_a_fresh_ok_from_both_kinds_is_up(self):
        rc, pushes, calls = self.run_script([self.LLM, self.AGENT], said={"106": self.now(), "107": self.now()}, chains=self.CHAINS)
        self.assertEqual((rc, [p[2] for p in pushes[1:]]), (0, [["success=true"], ["success=true"]]))
        self.assertEqual(calls, ["pct status 106", "pct exec 106 -- true", "pve-firewall status", "iptables -S veth106i0-OUT",
                                 "pct exec 106 -- cat /run/homelab/heartbeat", "qm status 107", "qm guest cmd 107 ping",
                                 "iptables -S tap107i0-OUT", "qm guest exec 107 --timeout 10 -- cat /run/homelab/heartbeat"])

    def test_the_guests_cause_is_the_error(self):
        self.assertEqual(self.pushed(said={"106": self.now("ollama-cpu-spill"), "107": self.now("mcp-auth-staging")}),
                         [["success=false", "error=ollama-cpu-spill"], ["success=false", "error=mcp-auth-staging"]])

    def test_an_old_verdict_is_stale_at_eleven_minutes(self):
        self.assertEqual(self.pushed(said={"106": self.now(ago=700), "107": self.now(ago=600)}),
                         [["success=false", "error=probe-stale"], ["success=true"]])

    def test_anything_else_the_guest_prints_is_not_passed_on(self):
        for text in ("", "ok", "123 Not-Plain", "123 ok extra", "123 a&error=b", "x" * 300):
            with self.subTest(text=text):
                self.assertEqual(self.pushed(said={"106": text, "107": text}), [["success=false", "error=probe-unreadable"]] * 2)
        self.assertEqual(self.pushed(said={}), [["success=false", "error=probe-unreadable"]] * 2)

    def test_a_stopped_firewall_or_a_missing_chain_is_guest_firewall(self):
        said = {"106": self.now(), "107": self.now()}
        for fw in ("Status: disabled/running", "Status: enabled/stopped", ""):
            with self.subTest(fw=fw):
                self.assertEqual(self.pushed(said=said, fw=fw), [["success=false", "error=guest-firewall"]] * 2)
        self.assertEqual(self.pushed(said=said, fw="Status: enabled/running (pending changes)"), [["success=true"]] * 2)
        self.assertEqual(self.pushed(said=said, chains=("tap107i0-OUT",)), [["success=false", "error=guest-firewall"], ["success=true"]])

    def test_a_stopped_guest_is_stopped_and_neither_read(self):
        _, pushes, calls = self.run_script([self.LLM], power={"106": "stopped"})
        self.assertEqual((pushes[1][2], calls), (["success=false", "error=stopped"], ["pct status 106"]))

    def test_a_guest_with_neither_flag_is_asked_nothing_more(self):
        _, pushes, calls = self.run_script(["db:lxc:101:home_guest-db:0", "x:lxc:102:home_guest-x:0:0:0"])
        self.assertEqual([p[2] for p in pushes[1:]], [["success=true"]] * 2)
        self.assertEqual(calls, ["pct status 101", "pct exec 101 -- true", "pct status 102", "pct exec 102 -- true"])


class GuestHeartbeatList(unittest.TestCase):
    """The filter that reads the site file's guests: who is pushed, and under which token."""

    def setUp(self):
        self.f = load_filters()["pve_host_guest_heartbeats"]

    def test_only_guests_that_name_an_endpoint_and_are_not_set_down(self):
        site = {"guests": [
            {"name": "db", "kind": "lxc", "vmid": 101, "heartbeat_endpoint": "home_guest-db"},
            {"name": "app-staging", "kind": "vm", "vmid": 102, "heartbeat_endpoint": "home_guest-app-staging", "options": {"agent": True}},
            {"name": "backup", "kind": "vm", "vmid": 105, "heartbeat_endpoint": "home_guest-backup", "options": {"cpu": "host"}},
            {"name": "scratch", "kind": "vm", "vmid": 120, "state": "down", "heartbeat_endpoint": "home_guest-scratch"},
            {"name": "up", "kind": "vm", "vmid": 121, "state": "up", "heartbeat_endpoint": "home_guest-up", "options": {"agent": True}},
            {"name": "quiet", "kind": "lxc", "vmid": 130}]}
        self.assertEqual(self.f(site), [
            {"name": "db", "key": "gatus_heartbeat_guest_db_token", "entry": "db:lxc:101:home_guest-db:0"},
            {"name": "app-staging", "key": "gatus_heartbeat_guest_app_staging_token", "entry": "app-staging:vm:102:home_guest-app-staging:1"},
            {"name": "backup", "key": "gatus_heartbeat_guest_backup_token", "entry": "backup:vm:105:home_guest-backup:0"},
            {"name": "up", "key": "gatus_heartbeat_guest_up_token", "entry": "up:vm:121:home_guest-up:1"}])
        self.assertEqual(self.f({}), [])
        self.assertEqual(self.f({"guests": []}), [])

    def test_a_probed_or_contained_guest_carries_both_flags(self):
        base = {"kind": "lxc", "vmid": 106, "heartbeat_endpoint": "home_guest-llm"}
        entries = [e["entry"] for e in self.f({"guests": [
            {**base, "name": "a", "heartbeat_probe": True, "contained": True}, {**base, "name": "b", "heartbeat_probe": True},
            {**base, "name": "c", "contained": True}, {**base, "name": "d", "heartbeat_probe": False}]})]
        self.assertEqual(entries, ["a:lxc:106:home_guest-llm:0:1:1", "b:lxc:106:home_guest-llm:0:1:0",
                                   "c:lxc:106:home_guest-llm:0:0:1", "d:lxc:106:home_guest-llm:0"])


class GuestHeartbeatTasks(unittest.TestCase):
    def setUp(self):
        self.tasks = yaml.safe_load((ROLE / "tasks/heartbeat-guests.yml").read_text())

    def test_the_role_runs_them_before_the_script_is_enabled(self):
        imported = [t.get("ansible.builtin.import_tasks") for t in yaml.safe_load((ROLE / "tasks/main.yml").read_text())]
        self.assertLess(imported.index("heartbeat-guests.yml"), imported.index("heartbeat.yml"))

    def test_a_missing_token_stops_the_play_with_what_to_run(self):
        first = self.tasks[0]
        self.assertIn("ansible.builtin.assert", first)
        self.assertIn("init-secrets", first["ansible.builtin.assert"]["fail_msg"])

    def test_the_token_files_are_private_never_logged_and_stale_ones_removed(self):
        (write,) = [t for t in self.tasks if t.get("ansible.builtin.template")]
        self.assertEqual((write["ansible.builtin.template"]["mode"], write.get("no_log")), ("0600", True))
        self.assertEqual(write["ansible.builtin.template"]["dest"], "/etc/pve-heartbeat.d/{{ item.name }}.curl")
        (folder,) = [t for t in self.tasks if t.get("ansible.builtin.file", {}).get("state") == "directory"]
        self.assertEqual((folder["ansible.builtin.file"]["path"], folder["ansible.builtin.file"]["mode"]), ("/etc/pve-heartbeat.d", "0700"))
        self.assertTrue([t for t in self.tasks if t.get("ansible.builtin.file", {}).get("state") == "absent"])

    def test_only_the_file_of_a_guest_no_longer_pushed_is_removed(self):
        # v0.2.9 compared the files with a path that kept a literal backslash, so every file it had just written was removed.
        (remove,) = [t for t in self.tasks if t.get("ansible.builtin.file", {}).get("state") == "absent"]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "play.yml").write_text(yaml.safe_dump([{
                "hosts": "localhost", "gather_facts": False,
                "vars": {"pve_host_guest_heartbeat_list": [{"name": "db"}, {"name": "xstockstrat-staging"}],
                         "_hb_guest_files": {"files": [{"path": "/etc/pve-heartbeat.d/db.curl"},
                                                       {"path": "/etc/pve-heartbeat.d/xstockstrat-staging.curl"},
                                                       {"path": "/etc/pve-heartbeat.d/gone.curl"}]}},
                "tasks": [{"ansible.builtin.debug": {"msg": "REMOVE {{ item }}"}, "loop": remove["loop"]}]}]))
            r = subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", "play.yml"], cwd=tmp,
                               capture_output=True, text=True,
                               env={**os.environ, "ANSIBLE_FILTER_PLUGINS": str(ROLE / "filter_plugins")})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(re.findall(r'"msg": "REMOVE (.*)"', r.stdout), ["/etc/pve-heartbeat.d/gone.curl"])

    def test_the_env_file_lists_the_guests(self):
        self.assertIn("GUESTS=(", (ROLE / "templates/pve-heartbeat.env.j2").read_text())


class PveshOptions(unittest.TestCase):
    def setUp(self):
        self.f = load_filters()

    def test_a_new_definition_passes_every_option(self):
        args = self.f["pve_host_args"]({"storage": "local-zfs", "type": "zfspool", "pool": "rpool/data",
                                        "content": "images,rootdir", "sparse": True})
        self.assertEqual(args, "--storage local-zfs --type zfspool --pool rpool/data --content images,rootdir --sparse 1")

    def test_values_are_quoted(self):
        self.assertEqual(self.f["pve_host_args"]({"schedule": "sat 02:30", "notes-template": "$(x)"}),
                         "--schedule 'sat 02:30' --notes-template '$(x)'")

    def test_an_unchanged_definition_has_no_changes(self):
        want = {"storage": "local-zfs", "type": "zfspool", "pool": "rpool/data", "content": "images,rootdir", "sparse": True}
        have = [{"storage": "local-zfs", "type": "zfspool", "pool": "rpool/data", "content": "rootdir,images", "sparse": 1,
                 "digest": "x"}]
        self.assertEqual(self.f["pve_host_changes"](want, have, "storage"), {})

    def test_changes_name_only_what_differs(self):
        want = {"id": "pve-setup-guests", "schedule": "03:15", "all": True, "prune-backups": "keep-daily=7,keep-weekly=4"}
        have = [{"id": "pve-setup-guests", "schedule": "03:30", "all": 1,
                 "prune-backups": {"keep-weekly": "4", "keep-daily": "7"}}]
        self.assertEqual(self.f["pve_host_changes"](want, have, "id"), {"schedule": "03:15"})

    def test_an_absent_definition_differs_in_everything_but_its_id(self):
        self.assertEqual(self.f["pve_host_changes"]({"id": "j", "schedule": "03:15"}, [], "id"), {"schedule": "03:15"})


class GrantFindings(unittest.TestCase):
    """What the role's runtime check reports from `pvesh get /access/permissions` for terraform@pve and its token."""

    def setUp(self):
        self.find = load_filters()["pve_host_grant_findings"]
        self.allowed = yaml.safe_load((ROLE / "vars/main.yml").read_text())["pve_host_allowed_privileges"]

    def findings(self, permissions, base=True):
        if base:
            permissions = {"/vms": {"VM.Allocate": 1}, **permissions}
        return self.find(permissions, ["local-zfs"], "localnetwork", self.allowed)

    def test_the_granted_paths_and_their_children_pass(self):
        self.assertEqual(self.findings({
            "/vms": {"VM.Allocate": 1}, "/vms/101": {"VM.Audit": 1}, "/storage/local-zfs": {"Datastore.AllocateSpace": 1},
            "/sdn/zones/localnetwork": {"SDN.Use": 1}, "/sdn/zones/localnetwork/vmbr0": {"SDN.Use": 1}}), [])

    def test_a_path_with_no_privileges_is_ignored(self):
        self.assertEqual(self.findings({"/": {}, "/nodes": {}}), [])

    def test_any_other_path_is_named_with_its_privileges(self):
        self.assertEqual(self.findings({"/storage/old": {"Datastore.Audit": 1}, "/nodes/pve": {"VM.Audit": 1},
                                        "/vmsx": {"VM.Audit": 1}, "/storage/local-zfs-2": {"Datastore.Audit": 1}}),
                         ["/nodes/pve (VM.Audit)", "/storage/local-zfs-2 (Datastore.Audit)",
                          "/storage/old (Datastore.Audit)", "/vmsx (VM.Audit)"])

    def test_a_privilege_outside_the_allowlist_is_named(self):
        self.assertEqual(self.findings({"/vms": {"VM.Allocate": 1, "VM.Monitor": 1}}), ["/vms: VM.Monitor"])

    def test_without_vm_allocate_on_vms_or_in_another_shape_it_fails(self):
        missing = "/vms: VM.Allocate missing"
        self.assertEqual(self.findings({}, base=False), [missing])
        self.assertEqual(self.findings({"/vms/101": {"VM.Allocate": 1}, "/vms": {"VM.Audit": 1}}, base=False), [missing])
        for other in ([], [{"path": "/vms", "VM.Allocate": 1}], None, "x"):
            with self.subTest(other=other):
                self.assertEqual(self.findings(other, base=False), [f"not a mapping of path to privileges: {type(other).__name__}"])


def zfs_task(name):
    return next(t for t in yaml.safe_load((ROLE / "tasks/zfs.yml").read_text()) if t["name"] == name)


class ArcCap(unittest.TestCase):
    """The replace task's regexp and replacement (Python re, multiline, as ansible.builtin.replace applies them)."""

    def replaced(self, text):
        args = zfs_task("The ARC cap at boot, where an options zfs line sets one")["ansible.builtin.replace"]
        return re.sub(args["regexp"], args["replace"].replace("{{ pve_host_zfs_arc_max_bytes }}", "42"),
                      text, flags=re.MULTILINE)

    def test_other_options_on_the_line_stay(self):
        self.assertEqual(self.replaced("options zfs zfs_prefetch_disable=1 zfs_arc_max=8589934592 zfs_txg_timeout=10\n"),
                         "options zfs zfs_prefetch_disable=1 zfs_arc_max=42 zfs_txg_timeout=10\n")

    def test_other_lines_stay(self):
        text = "# zfs_arc_max=1\noptions zfs zfs_arc_max=8589934592\noptions spl spl_kmem_cache_max_size=1\n"
        self.assertEqual(self.replaced(text), "# zfs_arc_max=1\noptions zfs zfs_arc_max=42\noptions spl spl_kmem_cache_max_size=1\n")

    def rendered(self, name, **variables):
        import jinja2
        defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
        return jinja2.Environment().from_string(defaults[name]).render(**variables).strip()

    def test_the_cap_is_the_site_files_mib_in_bytes(self):
        self.assertEqual(self.rendered("pve_host_zfs_arc_max_bytes", pve_host_arc_max_mib="3086"), "3235905536")
        self.assertNotIn("pve_host_zfs_arc_max_gib", "".join(p.read_text() for p in ROLE.rglob("*.yml")))

    def test_a_node_reads_its_own_cap(self):
        alone = {"kind": "standalone", "host": "pve", "arc_max_mib": 3086}
        self.assertEqual(self.rendered("pve_host_arc_max_mib", pve_host_site=alone, inventory_hostname="pve"), "3086")
        cluster = {"kind": "cluster", "members": [{"name": "a", "arc_max_mib": 2048}, {"name": "b", "arc_max_mib": 8192}]}
        self.assertEqual(self.rendered("pve_host_arc_max_mib", pve_host_site=cluster, inventory_hostname="b"), "8192")

    def test_check_mode_fails_when_the_hosts_cap_differs(self):
        task = zfs_task("The host's ARC cap is the site file's")
        self.assertEqual(task["when"], "ansible_check_mode")
        self.assertEqual(task["ansible.builtin.assert"]["that"], ["(_arc_now.content | b64decode | trim) == (pve_host_zfs_arc_max_bytes | string)"])


class CheckModeOnAFreshHost(unittest.TestCase):
    """A check before the first converge: a directory the role creates is not there yet, and get_url (unlike copy and
    template) fails in check mode on a missing directory. A download into one is skipped then, by that directory task's result."""
    WRITERS = ("ansible.builtin.get_url",)

    @staticmethod
    def items(task, value):
        """value for each loop item of task: {{ item }} and {{ item.<key> }} filled in."""
        loop = task.get("loop") if isinstance(task.get("loop"), list) else [None]
        for item in loop:
            if isinstance(item, dict):
                yield ITEM.sub(lambda m: str(item[m.group(1)]), value)
            else:
                yield value if item is None else value.replace("{{ item }}", str(item))

    def test_a_download_into_a_directory_the_role_creates_is_skipped_while_that_directory_is_only_planned(self):
        tasks = [(f.name, t) for f in sorted((ROLE / "tasks").glob("*.yml")) for t in yaml.safe_load(f.read_text())]
        created = {}
        for name, task in tasks:
            args = task.get("ansible.builtin.file") or {}
            if args.get("state") == "directory":
                for path in self.items(task, args["path"]):
                    created.setdefault(path, set()).add(task.get("register"))
        self.assertIn("/var/cache/homelab", created)
        checked = 0
        for name, task in tasks:
            for module in self.WRITERS:
                args = task.get(module)
                if not args:
                    continue
                for dest in self.items(task, args.get("dest") or args["path"]):
                    parent = os.path.dirname(dest)
                    if parent not in created:
                        continue
                    checked += 1
                    with self.subTest(file=name, task=task["name"], dest=dest):
                        when = str(task.get("when", ""))
                        guards = [f"not (ansible_check_mode and {r} is changed)" for r in created[parent] if r]
                        self.assertTrue("not ansible_check_mode" in when or any(g in when for g in guards),
                                        f"runs in check mode though {parent} may not exist: when: {when!r}")
        self.assertGreaterEqual(checked, 1)

    def test_a_hold_is_skipped_while_its_package_is_only_planned(self):
        """dpkg_selections fails on a package that is not installed, and in a check the install before it only reports a change."""
        tasks = yaml.safe_load((ROLE / "tasks/packages.yml").read_text())
        install = next(t for t in tasks if "ansible.builtin.apt" in t)
        holds = [t for t in tasks if "ansible.builtin.dpkg_selections" in t]
        self.assertEqual(len(holds), 1)
        self.assertEqual(sorted(n.split("=")[0] for n in install["ansible.builtin.apt"]["name"]), sorted(holds[0]["loop"]))
        self.assertLess(tasks.index(install), tasks.index(holds[0]))
        self.assertTrue(install.get("register"))
        self.assertEqual(holds[0].get("when"), f"not (ansible_check_mode and {install['register']} is changed)")


class ZramSwap(unittest.TestCase):
    """Compressed swap in RAM, only where the site file states a size: the generator pinned and held, its one device at
    that size, and nothing that fails in a check before the first converge (the package and its units are not there yet)."""

    @classmethod
    def setUpClass(cls):
        cls.tasks = yaml.safe_load((ROLE / "tasks/swap.yml").read_text())

    def task(self, module):
        found = [t for t in self.tasks if module in t]
        self.assertEqual(len(found), 1, module)
        return found[0]

    def rendered(self, **variables):
        import jinja2
        defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
        return jinja2.Environment().from_string(defaults["pve_host_zram_swap_mib"]).render(**variables).strip()

    def test_a_node_reads_its_own_size_and_none_is_zero(self):
        self.assertEqual(self.rendered(pve_host_site={"kind": "standalone", "host": "pve", "zram_swap_mib": 4096},
                                       inventory_hostname="pve"), "4096")
        self.assertEqual(self.rendered(pve_host_site={"kind": "standalone", "host": "pve"}, inventory_hostname="pve"), "0")
        cluster = {"kind": "cluster", "members": [{"name": "a"}, {"name": "b", "zram_swap_mib": 2048}]}
        self.assertEqual(self.rendered(pve_host_site=cluster, inventory_hostname="b"), "2048")
        self.assertEqual(self.rendered(pve_host_site=cluster, inventory_hostname="a"), "0")

    def test_a_node_reads_its_own_compression_and_none_is_empty(self):
        import jinja2
        text = yaml.safe_load((ROLE / "defaults/main.yml").read_text())["pve_host_zram_swap_algorithm"]
        render = lambda **v: jinja2.Environment().from_string(text).render(**v).strip()
        one = {"kind": "standalone", "host": "pve", "zram_swap_mib": 4096}
        self.assertEqual(render(pve_host_site=one | {"zram_swap_algorithm": "zstd"}, inventory_hostname="pve"), "zstd")
        self.assertEqual(render(pve_host_site=one, inventory_hostname="pve"), "")
        cluster = {"kind": "cluster", "members": [{"name": "a"}, {"name": "b", "zram_swap_algorithm": "lz4"}]}
        self.assertEqual(render(pve_host_site=cluster, inventory_hostname="b"), "lz4")

    def test_the_role_runs_it_and_every_task_needs_a_stated_size(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
        self.assertIn("swap.yml", [t.get("ansible.builtin.import_tasks") for t in main])
        for t in self.tasks:
            with self.subTest(task=t["name"]):
                self.assertIn("pve_host_zram_swap_mib | int > 0", str(t.get("when")))

    def test_the_generator_is_pinned_and_held(self):
        install = self.task("ansible.builtin.apt")
        self.assertEqual(install["ansible.builtin.apt"]["name"], "systemd-zram-generator={{ pve_zram_generator_package_version }}")
        pins = yaml.safe_load((ROOT / "playbooks/group_vars/all/pins.yml").read_text())
        self.assertRegex(pins["pve_zram_generator_package_version"], r"^\d[\w.+~-]*$")
        hold = self.task("ansible.builtin.dpkg_selections")
        self.assertEqual(hold["ansible.builtin.dpkg_selections"], {"name": "systemd-zram-generator", "selection": "hold"})
        self.assertIn(f"not (ansible_check_mode and {install['register']} is changed)", hold["when"])

    def test_one_device_of_the_stated_size_in_the_administrators_file(self):
        conf = self.task("ansible.builtin.copy")["ansible.builtin.copy"]
        self.assertEqual(conf["dest"], "/etc/systemd/zram-generator.conf")  # replaces the vendor file of the same name
        import jinja2
        render = lambda alg: jinja2.Environment(trim_blocks=True).from_string(conf["content"]).render(  # as Ansible renders
            pve_host_zram_swap_mib="4096", pve_host_zram_swap_algorithm=alg)
        head = "# Managed by Ansible (roles/pve_host).\n[zram0]\nzram-size = 4096\n"
        self.assertEqual(render(""), head)  # none stated: the kernel's default
        self.assertEqual(render("zstd"), head + "compression-algorithm = zstd\n")

    def test_a_changed_size_recreates_the_device_and_swap_is_on(self):
        install, conf = self.task("ansible.builtin.apt")["register"], self.task("ansible.builtin.copy")["register"]
        units = [t for t in self.tasks if "ansible.builtin.systemd_service" in t]
        by = {t["ansible.builtin.systemd_service"].get("name", "daemon"): t for t in units}
        self.assertEqual(list(by), ["daemon", "systemd-zram-setup@zram0.service", "dev-zram0.swap"])
        self.assertTrue(by["daemon"]["ansible.builtin.systemd_service"]["daemon_reload"])
        self.assertEqual(by["systemd-zram-setup@zram0.service"]["ansible.builtin.systemd_service"]["state"], "stopped")
        self.assertIn(f"{conf} is changed", by["systemd-zram-setup@zram0.service"]["when"])
        self.assertEqual(by["dev-zram0.swap"]["ansible.builtin.systemd_service"]["state"], "started")
        for name in ("systemd-zram-setup@zram0.service", "dev-zram0.swap"):  # units that a check on a fresh host does not have
            self.assertIn(f"not (ansible_check_mode and ({install} is changed or {conf} is changed))", by[name]["when"])


class TmpOnDisk(unittest.TestCase):
    """/tmp leaves RAM at the next boot; a converge never unmounts it under running programs."""

    def test_the_role_masks_the_mount_and_does_not_stop_it(self):
        main = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
        self.assertIn("tmp.yml", [t.get("ansible.builtin.import_tasks") for t in main])
        tasks = yaml.safe_load((ROLE / "tasks/tmp.yml").read_text())
        self.assertEqual([t["ansible.builtin.systemd_service"] for t in tasks], [{"name": "tmp.mount", "masked": True}])


class KernelPin(unittest.TestCase):
    """The pin the role reads from `proxmox-boot-tool kernel list`, rendered by Ansible with the task's own vars."""

    def pinned(self, stdout):
        task = zfs_task("The running kernel is the pinned one")
        with tempfile.TemporaryDirectory() as d:
            Path(d, "play.yml").write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "tasks": [
                {"ansible.builtin.debug": {"msg": "<<{{ _pinned }}>>"}, "vars": task["vars"]}]}]))
            Path(d, "extra.json").write_text(json.dumps({"_kernels": {"stdout": stdout}}))
            r = subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", "play.yml", "-e", "@extra.json"],
                               cwd=d, env=child_env({}), capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            return re.search(r"<<(.*)>>", r.stdout)[1]

    def test_a_pinned_kernel(self):
        self.assertEqual(self.pinned("Manually selected kernels:\nNone.\n\nAutomatically selected kernels:\n6.8.12-4-pve\n\n"
                                     "Pinned kernel:\n6.8.12-4-pve\n"), "6.8.12-4-pve")

    def test_none_is_no_pin(self):
        self.assertEqual(self.pinned("Automatically selected kernels:\n6.8.12-4-pve\n\nPinned kernel:\nNone.\n"), "")

    def test_no_pinned_section_is_no_pin(self):
        self.assertEqual(self.pinned("Automatically selected kernels:\n6.8.12-4-pve\n"), "")


if __name__ == "__main__":
    unittest.main()
