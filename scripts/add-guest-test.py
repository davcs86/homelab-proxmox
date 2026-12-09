#!/usr/bin/env python3
"""First contact (first-contact.sh against a fake pct and qm, the guest's own tools faked, every absolute path rewritten
under a temporary root), guest-facts.py, the guest plays' two environments and guest updates. Needs the platform checked
out beside this repository; no root, no network."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import caller_path, child_env, isolate  # noqa: E402

isolate()

EXAMPLE = ROOT / "examples/instance-home"
WF = ROOT / ".github/workflows"
FIRST_CONTACT = ROOT / "scripts/first-contact.sh"
FACTS = ROOT / "scripts/guest-facts.py"
# Host paths, then the guest's: each is rewritten under the test's root.
PATHS = ["/var/lib/homelab/first-contact", "/etc/sudoers.d", "/etc/apt/sources.list.d", "/usr/share/keyrings", "/etc/ssh",
         "/etc/os-release", "/run/first-contact"]
JOIN_KEY = "hskey-auth-Zq8example0joinkey0value"


def throwaway_host_key():
    """A fresh ed25519 public key, its private half discarded: the tree holds no key outside the examples."""
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", f"{d}/k"], env=child_env({}), check=True)
        return " ".join(Path(d, "k.pub").read_text().split()[:2])


HOST_KEY = throwaway_host_key()
_VARS = yaml.safe_load((EXAMPLE / "inventory/group_vars/all/main.yml").read_text())
DEPLOY_KEY, ADMIN_KEYS = _VARS["deploy_ssh_public_key"], _VARS["admin_ssh_public_keys"]
GUEST_WORKFLOWS = {"home-guest.yml": "guest", "home-db-host.yml": "db", "home-app-host.yml": "app"}

FAKE_PCT = r"""#!/usr/bin/env bash
printf '%s\0' pct "$@" >> "$ARGV_LOG"; printf '\n' >> "$ARGV_LOG"
case "$1" in
  status) echo "status: $(cat "$G/power")" ;;
  reboot|start) echo "pct $1 $2" >> "$CALLS"; echo running > "$G/power" ;;
  exec) [ "$(cat "$G/power")" = running ] || exit 1; shift 2; [ "$1" = -- ] && shift; exec "$@" ;;
  *) echo "pct $*: not faked" >&2; exit 2 ;;
esac
"""
# qm guest exec prints the agent's JSON, as Proxmox does.
FAKE_QM = r"""#!/usr/bin/env bash
printf '%s\0' qm "$@" >> "$ARGV_LOG"; printf '\n' >> "$ARGV_LOG"
case "$1" in
  status) echo "status: $(cat "$G/power")" ;;
  reboot|start) echo "qm $1 $2" >> "$CALLS"; echo running > "$G/power" ;;
  guest)
    [ "$(cat "$G/power")" = running ] || exit 1
    case "$2" in
      ping) exit 0 ;;
      exec)
        shift 3
        while [ "$1" != -- ]; do shift; done
        shift
        out="$("$@" 2> "$G/err")" && rc=0 || rc=$?
        python3 -c 'import json, sys; print(json.dumps({"exited": 1, "exitcode": int(sys.argv[1]), "out-data": sys.argv[2], "err-data": open(sys.argv[3]).read()}))' "$rc" "$out" "$G/err" ;;
    esac ;;
  *) echo "qm $*: not faked" >&2; exit 2 ;;
esac
"""
# The guest's tools: each records its argv; state lives under $G.
FAKE_GUEST = {
    "apt-get": r"""case " $* " in *" install "*) for a in "$@"; do case "$a" in -*|install) ;; *=*) echo "${a#*=}" > "$G/pkg/${a%%=*}" ;; *) echo 1 > "$G/pkg/$a" ;; esac; done ;; esac""",
    "apt-mark": r"""echo "$*" >> "$G/held" """,
    "dpkg-query": r"""p="${!#}"; [ -f "$G/pkg/$p" ] || exit 1
case "$*" in *Status*) printf 'install ok installed' ;; *Version*) cat "$G/pkg/$p" | tr -d '\n' ;; esac""",
    "systemctl": "exit 0",
    "curl": r"""while [ "$#" -gt 1 ]; do [ "$1" = -o ] && { : > "$2"; }; shift; done""",
    "useradd": r"""u="${!#}"; mkdir -p "$G/home/$u"; touch "$G/users/$u" """,
    "usermod": "exit 0",
    "getent": r"""[ -f "$G/users/$2" ] || exit 2; echo "$2:x:1000:1000::$G/home/$2:/bin/bash" """,
    "visudo": "exit 0",
    "chown": "exit 0",
    "ssh-keygen": "exit 0",
    "cloud-init": "exit 0",
    "sleep": "exit 0",
    "tailscale": r"""case "$1" in
  status) if [ -f "$G/ts-up" ]; then echo '{ "BackendState": "Running" }'; else echo '{ "BackendState": "NeedsLogin" }'; fi ;;
  up) for a in "$@"; do case "$a" in --auth-key=file:*) cp "${a#--auth-key=file:}" "$G/ts-key" ;; esac; done; touch "$G/ts-up" ;;
esac""",
}


def contact(kind="lxc", **over):
    c = {"site": "example", "guest": "db", "kind": kind, "vmid": 101, "tailnet_name": "db", "deploy_user": "deploy",
         "deploy_key": DEPLOY_KEY, "admin_user": "ops_admin", "admin_keys": list(ADMIN_KEYS),
         "tailscale_version": "1.98.10", "login_server": "https://hs.example.com"}
    c.update(over)
    return c


class FirstContact(unittest.TestCase):
    """first-contact.sh on a node, as root: restart unless done, sudo, Tailscale, users, the join, the marker, the key."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        self.root, self.g, bin_dir = self.work / "root", self.work / "guest", self.work / "bin"
        for d in (self.g / "pkg", self.g / "users", self.g / "home", bin_dir, self.root / "etc/ssh", self.root / "etc/sudoers.d",
                  self.root / "etc/apt/sources.list.d", self.root / "usr/share/keyrings", self.root / "run"):
            d.mkdir(parents=True)
        text = FIRST_CONTACT.read_text()
        for p in PATHS:
            self.assertIn(p, text, f"first-contact.sh uses {p}")
            text = text.replace(p, f"{self.root}{p}")
        self.script = self.work / "run/first-contact.sh"
        self.script.parent.mkdir()
        self.script.write_text(text)
        (self.root / "etc/os-release").write_text("ID=debian\nVERSION_CODENAME=trixie\n")
        (self.root / "etc/ssh/ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@db\n")
        (self.g / "power").write_text("running\n")
        for name, body in {"pct": FAKE_PCT, "qm": FAKE_QM, **{k: f"#!/usr/bin/env bash\n{v}\n" for k, v in FAKE_GUEST.items()}}.items():
            if name not in ("pct", "qm"):
                body = body.replace("#!/usr/bin/env bash\n", "#!/usr/bin/env bash\nprintf '%s\\0' " + name +
                                    " \"$@\" >> \"$ARGV_LOG\"; printf '\\n' >> \"$ARGV_LOG\"\n", 1)
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.env = {"PATH": f"{bin_dir}:{caller_path()}", "G": str(self.g), "CALLS": str(self.work / "calls"),
                    "ARGV_LOG": str(self.work / "argv")}

    def done(self, guest="db"):
        return self.root / f"var/lib/homelab/first-contact/{guest}.done"

    def run_fc(self, c=None, key=JOIN_KEY, args=("example", "db")):
        (self.script.parent / "contact.json").write_text(json.dumps(c or contact()))
        return subprocess.run(["bash", str(self.script), *args], input=key, env=child_env(self.env), capture_output=True,
                              text=True, check=False)

    def calls(self):
        p = self.work / "calls"
        return p.read_text().splitlines() if p.exists() else []

    def test_resume_after_create(self):
        """The guest exists, running, with root-only settings an earlier apply added; no marker: it restarts first."""
        for kind, restart in (("lxc", "pct reboot 101"), ("vm", "qm reboot 101")):
            with self.subTest(kind=kind):
                self.setUp()
                self.assertFalse(self.done().exists())
                r = self.run_fc(contact(kind))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.calls(), [restart])
                self.assertTrue(self.done().exists())
                self.assertEqual(r.stdout.splitlines()[-1], f"host-key {HOST_KEY}")
                self.assertEqual((self.g / "pkg/tailscale").read_text().strip(), "1.98.10")
                self.assertTrue((self.g / "users/deploy").exists() and (self.g / "users/ops_admin").exists())
                self.assertEqual((self.g / "home/deploy/.ssh/authorized_keys").read_text(), contact()["deploy_key"] + "\n")
                self.assertEqual((self.root / "etc/sudoers.d/20-deploy").read_text(), "deploy ALL=(ALL:ALL) NOPASSWD: ALL\n")
                self.assertEqual((self.g / "ts-key").read_text(), JOIN_KEY)
                self.assertIn("hold tailscale", (self.g / "held").read_text())
        self.setUp()
        (self.g / "power").write_text("stopped\n")
        r = self.run_fc()
        self.assertEqual((r.returncode, self.calls()), (0, ["pct start 101"]), r.stdout + r.stderr)

    def test_no_restart_after_done(self):
        self.done().parent.mkdir(parents=True)
        self.done().touch()
        (self.g / "ts-up").touch()
        r = self.run_fc(key="")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(r.stdout.splitlines()[-1], f"host-key {HOST_KEY}")
        # A second run changes nothing in the guest either.
        before = sorted(p.name for p in (self.g / "pkg").iterdir())
        r = self.run_fc(key="")
        self.assertEqual((r.returncode, self.calls(), sorted(p.name for p in (self.g / "pkg").iterdir())), (0, [], before))

    def test_a_guest_off_the_tailnet_without_its_join_file_fails_with_the_reason(self):
        r = self.run_fc(key="")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("join file is gone", r.stdout + r.stderr)
        self.assertFalse(self.done().exists())

    def test_join_key_never_in_argv(self):
        for kind in ("lxc", "vm"):
            with self.subTest(kind=kind):
                self.setUp()
                r = self.run_fc(contact(kind))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                argv = (self.work / "argv").read_text()
                self.assertIn("--auth-key=file:", argv)
                self.assertNotIn(JOIN_KEY, argv)
                self.assertNotIn(JOIN_KEY, r.stdout + r.stderr)
                self.assertEqual((self.g / "ts-key").read_text(), JOIN_KEY)
                self.assertEqual(list((self.root / "run").iterdir()), [], "the key file is removed")
        # The workflow pipes the decrypted key to ssh; neither names it on a command line.
        step = first_contact_step()
        self.assertRegex(step["run"], r'jq -er \.tailscale_authkey "\$RUNNER_TEMP/join\.json" \|')
        self.assertNotIn("--auth-key", (WF / "home-proxmox-apply.yml").read_text())
        self.assertNotIn("tailscale_authkey }}", (WF / "home-proxmox-apply.yml").read_text())

    def test_the_apply_step_end_to_end(self):
        """home-proxmox-apply.yml's first-contact step with a fake ssh, sudo, pvesh and ansible around the real scripts."""
        ws = self.work / "ws"
        inst, _ = fixture_instance(ws)
        (ws / "home/scripts").mkdir(parents=True)
        (ws / "platform").mkdir()
        shutil.copy(self.script, ws / "home/scripts/first-contact.sh")
        for f in ("guest-facts.py", "summary.py"):
            shutil.copy(ROOT / "scripts" / f, ws / "home/scripts" / f)
        bin_dir = Path(self.env["PATH"].split(":")[0])
        fakes = {
            "ssh": 'while [ "$#" -gt 0 ]; do case "$1" in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done\n'
                   'echo "$1" >> "$WS/ssh-hosts"; shift\nexec bash -c "$*"',
            "sudo": 'exec "$@"',
            "pvesh": "echo '[{\"vmid\": 101, \"type\": \"lxc\", \"node\": \"pve\", \"name\": \"db\"}]'",
            # Writes what Ansible would resolve from the example's inventory to the copy's dest.
            "ansible": 'python3 -c \'import json, sys; json.dump({"deploy_user": "deploy", "admin_user": "ops_admin", '
                       '"admin_keys": sys.argv[2:], "login_server": "https://hs.example.com", "deploy_key": sys.argv[2], '
                       '"tailscale_version": "1.98.10"}, open(json.loads(sys.argv[1])["dest"], "w"))\' "${!#}" '
                       f'"{contact()["admin_keys"][0]}"',
        }
        for name, body in fakes.items():
            (bin_dir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
            (bin_dir / name).chmod(0o755)
        tmp = ws / "runner-temp"
        tmp.mkdir()
        (tmp / "addresses.json").write_text('{"pve": "100.64.0.20"}')
        (tmp / "root-only.txt").write_text("added db tun\npending-restart db\n")
        (tmp / "join.json").write_text(json.dumps({"tailscale_authkey": JOIN_KEY}))
        run = first_contact_step()["run"].replace("/var/lib/homelab/first-contact/run", str(self.script.parent))
        env = {**self.env, "WS": str(ws), "SITE": "example", "TARGET": "db", "TF_HOST": "pve", "RUNNER_TEMP": str(tmp),
               "GITHUB_OUTPUT": str(tmp / "output"), "PLATFORM_INSTANCE_DIR": str(inst)}
        r = bash(run, env, ws / "platform")
        log = (tmp / "job.log").read_text()
        self.assertEqual(r.returncode, 0, log)
        self.assertEqual((tmp / "output").read_text(), f"host_key={HOST_KEY}\n")
        self.assertEqual((tmp / "root-only.txt").read_text(), "added db tun\n")
        self.assertFalse((tmp / "join.json").exists())
        self.assertEqual(self.calls(), ["pct reboot 101"])
        self.assertEqual((ws / "ssh-hosts").read_text().split(), ["homelab@100.64.0.20"] * 3)
        self.assertNotIn(JOIN_KEY, log + (self.work / "argv").read_text())
        self.assertEqual((self.g / "ts-key").read_text(), JOIN_KEY)
        self.assertEqual(json.loads((self.script.parent / "contact.json").read_text())["tailnet_name"], "pg")

    def test_contact_values_are_checked_before_anything_runs(self):
        bad = [contact(guest="other"), contact(site="x"), contact(kind="ct"), contact(vmid="101"), contact(tailnet_name="a b"),
               contact(deploy_user="root;x"), contact(deploy_key=f"{DEPLOY_KEY}\n{DEPLOY_KEY}"), contact(admin_keys=[]),
               contact(tailscale_version="latest"), contact(login_server="http://hs.example.com")]
        for c in bad:
            with self.subTest(c=c):
                self.setUp()
                r = self.run_fc(c)
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse((self.work / "argv").exists(), "no pct, qm or guest command ran")


def first_contact_step():
    steps = yaml.safe_load((WF / "home-proxmox-apply.yml").read_text())["jobs"]["apply"]["steps"]
    return next(s for s in steps if s.get("id") == "first-contact")


def fixture_instance(tmp):
    """The example, plus what add-guest reads: a guests group, tags, a node rule in .sops.yaml and guests of every kind."""
    inst = Path(tmp, "inst")
    shutil.copytree(EXAMPLE, inst)
    site_file = inst / "nodes/example.yml"
    site = yaml.safe_load(site_file.read_text())
    site["guests"] += [{"name": "vault", "kind": "lxc", "vmid": 130, "secrets": "node"},
                       {"name": "old", "kind": "lxc", "vmid": 131, "retired": True},
                       {"name": "legacy", "kind": "lxc", "vmid": 132, "unmanaged_reason": "kept by hand"},
                       {"name": "stray", "kind": "lxc", "vmid": 133}]
    site_file.write_text(yaml.safe_dump(site, sort_keys=False))
    hosts_file = inst / "inventory/hosts.yml"
    hosts = yaml.safe_load(hosts_file.read_text())
    children = hosts["all"]["children"]
    children["database"]["hosts"]["db"]["tailnet_host_tag"] = "tag:db"
    children["guests"] = {"hosts": {"db": {}, "app": {}, "app-staging": {}, "vault": {"tailnet_host_tag": "tag:vault"}}}
    hosts_file.write_text(yaml.safe_dump(hosts, sort_keys=False))
    main = yaml.safe_load((inst / "inventory/group_vars/all/main.yml").read_text())
    owner, node = main["admin_ssh_public_keys"][0], site["ssh_public_key"]
    (inst / "inventory/group_vars/all/node.yml").write_text(f"---\nsops_owner_recipient: \"{owner}\"\ndb_tailnet_hostname: pg\n")
    (inst / ".sops.yaml").write_text(yaml.safe_dump({"creation_rules": [
        {"path_regex": r"secrets/nodes/example/heartbeat\.sops\.yaml$", "age": f"{owner}, {node}, fixture-production"},
        {"path_regex": r"secrets/nodes/example/.*\.sops\.yaml$", "age": f"{owner}, {node}"},
        {"path_regex": r"secrets/.*\.sops\.yaml$", "age": "fixture-production"}]}))
    two = lambda k: " ".join(k.split()[:2])  # noqa: E731
    return inst, f"{two(node)},{two(owner)}"


def facts(inst, guest, site="example"):
    r = subprocess.run([sys.executable, str(FACTS), str(inst), site, guest], env=child_env({}), capture_output=True,
                       text=True, check=False)
    return r, dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


class GuestFacts(unittest.TestCase):
    def test_guest_facts_outputs(self):
        with tempfile.TemporaryDirectory() as d:
            inst, recipients = fixture_instance(d)
            want = {
                "db": {"tag": "tag:db", "alias": "db", "tailnet_name": "pg", "environment": "production",
                       "plays": '["guest", "db-host"]', "configure": "true"},
                "app": {"tag": "tag:app", "alias": "app", "tailnet_name": "app", "environment": "production",
                        "plays": '["guest", "app-host"]', "configure": "true"},
                "backup": {"tag": "tag:backup", "alias": "", "tailnet_name": "backup", "environment": "production",
                           "plays": "[]", "configure": "false"},
                "vault": {"tag": "tag:vault", "alias": "vault", "tailnet_name": "vault", "environment": "proxmox-example",
                          "plays": '["guest"]', "configure": "true"},
            }
            for guest, expected in want.items():
                with self.subTest(guest=guest):
                    r, out = facts(inst, guest)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(out, {**expected, "recipients": recipients})
                    self.assertEqual(len(r.stdout.splitlines()), 7)

    def test_guest_facts_refuses_retired(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            hosts = yaml.safe_load((inst / "inventory/hosts.yml").read_text())
            hosts["all"]["children"]["guests"]["hosts"]["backup"] = {}
            (inst / "inventory/hosts.yml").write_text(yaml.safe_dump(hosts))
            for guest, why in (("old", "retired"), ("legacy", "unmanaged"), ("stray", "not in the inventory"),
                               ("backup", "configure: false"), ("nobody", "not a guest"), ("x;y", "not a plain name")):
                with self.subTest(guest=guest):
                    r, _ = facts(inst, guest)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertEqual(r.stdout, "", "nothing reaches the job's outputs")
                    self.assertIn(why, r.stderr)

    def test_recipients_are_the_nodes_rule_exactly(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            sops = yaml.safe_load((inst / ".sops.yaml").read_text())
            sops["creation_rules"][1]["age"] += ", fixture-production"
            (inst / ".sops.yaml").write_text(yaml.safe_dump(sops))
            r, _ = facts(inst, "db")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("the owner's and the node's", r.stderr)


def step_named(name, prefix):
    steps = yaml.safe_load((WF / name).read_text())["jobs"]["run"]["steps"]
    return next(s for s in steps if s.get("name", "").startswith(prefix) or prefix in s.get("run", ""))


def bash(script, env, cwd):
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], cwd=cwd, env=child_env(env),
                          capture_output=True, text=True, check=False)


class NodeEnvironment(unittest.TestCase):
    """The guest plays in production (deploy key, tag:ci) or in proxmox-<site> (node key, tag:ci-<site>, own secrets)."""

    def test_node_secrets_uses_node_env(self):
        site_key = yaml.safe_load((EXAMPLE / "nodes/example.yml").read_text())["ssh_public_key"]
        for name, play in GUEST_WORKFLOWS.items():
            creds = step_named(name, "Credentials")
            self.assertEqual(creds["env"]["SSH_KEY"],
                             "${{ inputs.environment == 'production' && secrets.DEPLOY_SSH_KEY || secrets.NODE_SSH_KEY }}")
            self.assertNotIn("DEPLOY_SSH_KEY", creds["run"])
            join, play_step = step_named(name, "Join the tailnet"), step_named(name, "ansible-playbook")
            for environment, host in (("production", "vault"), ("proxmox-example", "vault")):
                with self.subTest(name=name, environment=environment), tempfile.TemporaryDirectory() as d:
                    plat = Path(d, "platform")
                    (plat / "scripts").mkdir(parents=True)
                    (plat / "scripts/instance.sh").write_text(f'EDGE_SECRETS_DIR="{d}/inst/secrets"\n')
                    (plat / "scripts/runner-tailnet.sh").write_text('#!/bin/sh\necho "$*" > "$TS_ARGS"\n')
                    (plat / "scripts/runner-tailnet.sh").chmod(0o755)
                    shutil.copytree(EXAMPLE, Path(d, "inst"))
                    Path(d, "inst/secrets/nodes/example").mkdir(parents=True)
                    Path(d, "inst/secrets/nodes/example/ci-authkey.sops.yaml").write_text("x: y\n")
                    bin_dir = Path(d, "bin")
                    bin_dir.mkdir()
                    (bin_dir / "ansible-playbook").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                    (bin_dir / "ansible-playbook").chmod(0o755)
                    env = {"ENVIRONMENT": environment, "SITE": "example", "HOST": host, "MODE": "converge",
                           "PLATFORM_INSTANCE_DIR": str(Path(d, "inst")), "RUNNER_TEMP": d, "TS_ARGS": str(Path(d, "ts")),
                           "ARGS_FILE": str(Path(d, "args")), "PATH": f"{bin_dir}:{caller_path()}",
                           **{k: "100.64.0.9" for k in ("DB_IP", "VM_IP", "GUEST_IP")}}
                    r = bash(join["run"], env, plat)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    ts = Path(d, "ts").read_text().split()
                    r = bash(play_step["run"], env, plat)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    args = Path(d, "args").read_text().splitlines()
                    node_vars = [a[1:] for a in args if a.startswith("@") and a.endswith("node-vars.json")]
                    if environment == "production":
                        self.assertEqual(ts[:2], ["up", "ci"])
                        self.assertEqual(node_vars, [])
                    else:
                        self.assertEqual(ts, ["up", "key", "secrets/nodes/example/ci-authkey.sops.yaml", "tailscale_authkey", host])
                        self.assertEqual(json.loads(Path(node_vars[0]).read_text()),
                                         {"secrets_load_files": [f"nodes/example/guests/{host}.sops.yaml"],
                                          "deploy_authorized_key": site_key})
                    self.assertEqual(args[args.index("--limit") + 1], host)

    def test_the_environment_is_production_or_the_sites_and_checked_before_any_secret(self):
        for name in GUEST_WORKFLOWS:
            steps = yaml.safe_load((WF / name).read_text())["jobs"]["run"]["steps"]
            at = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("The inputs"))
            first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
            self.assertLess(at, first_secret)
            cases = (("production", "", "", 0), ("production", "", "vault", 0), ("proxmox-example", "example", "vault", 0),
                     ("proxmox-example", "example", "", 1), ("proxmox-example", "other", "vault", 1),
                     ("proxmox-other", "other", "vault", 1), ("staging", "", "vault", 1), ("proxmox-", "", "vault", 1),
                     ("production", "", "a b", 1), ("production", "", "-x", 1))
            for environment, site, host, rc in cases:
                if name != "home-db-host.yml" and not host and rc == 0:
                    rc = 1  # one guest per run: the play reaches it by the address the runner looks up
                with self.subTest(name=name, environment=environment, site=site, host=host), tempfile.TemporaryDirectory() as d:
                    shutil.copytree(EXAMPLE, Path(d, "inst"))
                    env = {"ENVIRONMENT": environment, "SITE": site, "HOST": host, "PLATFORM_INSTANCE_DIR": str(Path(d, "inst"))}
                    r = bash(steps[at]["run"], env, d)
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)


class Update(unittest.TestCase):
    def test_update_holds_pins(self):
        tasks = yaml.safe_load((ROOT / "roles/guest/tasks/update.yml").read_text())
        hold = next(i for i, t in enumerate(tasks) if (t.get("ansible.builtin.dpkg_selections") or {}).get("selection") == "hold")
        upgrade = next(i for i, t in enumerate(tasks) if (t.get("ansible.builtin.apt") or {}).get("upgrade") == "full")
        self.assertLess(hold, upgrade)
        self.assertIn("guest_pins", tasks[hold]["loop"])
        report = [t for t in tasks[upgrade:] if (t.get("ansible.builtin.stat") or {}).get("path") == "/var/run/reboot-required"]
        self.assertEqual(len(report), 1)
        for f in [*(ROOT / "roles/guest").rglob("*.yml"), ROOT / "playbooks/guest.yml", ROOT / "playbooks/guest-update.yml"]:
            self.assertNotRegex(f.read_text(), r"\breboot\s*:|ansible\.builtin\.reboot|\bshutdown\b|systemctl reboot", f)
        # The pins: every *_package_version this repository pins for a guest, Tailscale's and Docker's from the platform.
        pins = yaml.safe_load((ROOT / "playbooks/group_vars/all/pins.yml").read_text())
        guest_pin_vars = {k for k in pins if k.endswith("_package_version") and not k.startswith("pve_")}
        text = (ROOT / "roles/guest/vars/main.yml").read_text()
        for k in [*guest_pin_vars, "tailscale_package_version", "docker_packages_debian13"]:
            self.assertIn(k, text)
        rendered = render_guest_pins()
        versions = yaml.safe_load((PLATFORM / "versions.yml").read_text())
        db_holds = render_db_holds()
        self.assertEqual(set(rendered), {"tailscale", *versions["docker_packages_debian13"], *db_holds})
        self.assertEqual(rendered["tailscale"], versions["tailscale_package_version"])
        self.assertEqual(rendered["pgbouncer"], pins["db_pgbouncer_package_version"])

    def test_update_mode_runs_the_update_play_limited(self):
        for name, play in GUEST_WORKFLOWS.items():
            s = step_named(name, "ansible-playbook")
            for host, limit in (("vault", "vault"), ("", "database")):
                if not host and name != "home-db-host.yml":
                    continue
                with self.subTest(name=name, host=host), tempfile.TemporaryDirectory() as d:
                    bin_dir = Path(d, "bin")
                    bin_dir.mkdir()
                    (bin_dir / "ansible-playbook").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                    (bin_dir / "ansible-playbook").chmod(0o755)
                    env = {"ENVIRONMENT": "production", "SITE": "", "HOST": host, "MODE": "update", "RUNNER_TEMP": d,
                           "ARGS_FILE": str(Path(d, "args")), "PATH": f"{bin_dir}:{caller_path()}",
                           **{k: "100.64.0.9" for k in ("DB_IP", "VM_IP", "GUEST_IP")}}
                    r = bash(s["run"], env, d)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    args = Path(d, "args").read_text().splitlines()
                    self.assertEqual(args[0], "../home/playbooks/guest-update.yml")
                    self.assertNotIn("--check", args)
                    self.assertEqual(args[args.index("--limit") + 1], limit)
        play = yaml.safe_load((ROOT / "playbooks/guest-update.yml").read_text())[-1]
        self.assertEqual(play["hosts"], "guests:database:apps")


def ansible_render(expressions, extra_files, play_vars=None):
    """Renders {name: jinja} on localhost with the platform's versions, this repository's pins and the example's vars."""
    with tempfile.TemporaryDirectory() as d:
        out = Path(d, "out.json")
        play = [{"hosts": "localhost", "gather_facts": False, "vars": play_vars or {}, "tasks": [
            *[{"ansible.builtin.include_vars": str(f)} for f in extra_files],
            {"ansible.builtin.copy": {"dest": str(out), "content": "{{ _r | to_json }}"},
             "vars": {"_r": "{{ {" + ", ".join(f"'{k}': {v}" for k, v in expressions.items()) + "} }}"}}]}]
        Path(d, "p.yml").write_text(yaml.safe_dump(play))
        files = [PLATFORM / "playbooks/group_vars/all/versions.yml", ROOT / "playbooks/group_vars/all/pins.yml",
                 EXAMPLE / "inventory/group_vars/all/main.yml"]
        r = subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", str(Path(d, "p.yml")),
                            *[a for f in files for a in ("-e", f"@{f}")]], env=child_env({"ANSIBLE_NOCOLOR": "1"}),
                           capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        return json.loads(out.read_text())


def render_guest_pins():
    return ansible_render({"pins": "guest_pins"}, [ROOT / "roles/guest/vars/main.yml"])["pins"]


def render_db_holds():
    tasks = yaml.safe_load((ROOT / "roles/db_host/tasks/packages.yml").read_text())
    loop = next(t["loop"] for t in tasks if (t.get("ansible.builtin.dpkg_selections") or {}).get("selection") == "hold")
    return ansible_render({"holds": "_holds"}, [], {"_holds": loop})["holds"]


if __name__ == "__main__":
    unittest.main()
