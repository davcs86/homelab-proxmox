#!/usr/bin/env python3
"""First contact (first-contact.sh against a fake pct and qm, the guest's own tools faked, every absolute path rewritten
under a temporary root), guest-facts.py, the guest plays' two environments and guest updates. Needs the platform checked
out beside this repository; no root, no network."""
import json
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
PLAY_WF = "home-play.yml"  # the one workflow that runs a guest play
# {a guest play: what its caller passes home-play.yml besides playbook} (README)
GUEST_PLAYS = {"guest": {}, "db": {"address_variable": "db_tailnet_address", "host_group": "database"},
                   "app": {"address_variable": "app_tailnet_address"}, "llm": {}, "print": {}, "memory": {}, "service-vm": {}}


def play_env(name):
    """What home-play.yml's job reads of the play, address variable and group a play's caller passes it."""
    inputs = yaml.safe_load((WF / PLAY_WF).read_text())[True]["workflow_call"]["inputs"]
    given = {k: v.get("default") for k, v in inputs.items()} | {"playbook": name} | GUEST_PLAYS[name]
    return {"PLAY": given["playbook"], "ADDRESS": given["address_variable"], "GROUP": given["host_group"]}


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
      # As Proxmox: the agent's ping is "qm guest cmd <vmid> ping"; there is no "qm guest ping".
      cmd) [ "$4" = ping ] || { echo "qm $*: not faked" >&2; exit 2; } ;;
      ping) echo "ERROR: unknown command 'qm guest ping'" >&2; exit 255 ;;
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
         "deploy_key": DEPLOY_KEY, "admin_keys": list(ADMIN_KEYS),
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

    def done(self, guest="db", vmid=101):
        return self.root / f"var/lib/homelab/first-contact/{guest}.{vmid}.done"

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
                # Only deploy, with its key and the admin keys (spec 5.5); tailnet_host's converge makes the admin user.
                self.assertEqual([p.name for p in (self.g / "users").iterdir()], ["deploy"])
                self.assertEqual((self.g / "home/deploy/.ssh/authorized_keys").read_text(),
                                 "".join(f"{k}\n" for k in [DEPLOY_KEY, *ADMIN_KEYS]))
                self.assertEqual([p.name for p in (self.root / "etc/sudoers.d").iterdir()], ["20-deploy"])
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

    def test_a_retired_guests_marker_does_not_skip_the_restart_of_a_new_guest_with_its_name(self):
        r = self.run_fc(contact(vmid=100))
        self.assertEqual((r.returncode, self.calls()), (0, ["pct reboot 100"]), r.stdout + r.stderr)
        r = self.run_fc()
        self.assertEqual((r.returncode, self.calls()), (0, ["pct reboot 100", "pct reboot 101"]), r.stdout + r.stderr)
        self.assertTrue(self.done(vmid=100).exists() and self.done().exists())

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
        site = yaml.safe_load((inst / "nodes/example.yml").read_text())
        site["guests"][0]["adopted"] = False  # db, as Terraform would create it: first contact refuses an adopted guest
        (inst / "nodes/example.yml").write_text(yaml.safe_dump(site, sort_keys=False))
        (ws / "home/scripts").mkdir(parents=True)
        (ws / "platform").mkdir()
        shutil.copy(self.script, ws / "home/scripts/first-contact.sh")
        for f in ("guest-facts.py", "summary.py", "ssh-lib.sh"):
            shutil.copy(ROOT / "scripts" / f, ws / "home/scripts" / f)
        bin_dir = Path(self.env["PATH"].split(":")[0])
        fakes = {
            "ssh": 'while [ "$#" -gt 0 ]; do case "$1" in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done\n'
                   'echo "$1" >> "$WS/ssh-hosts"; shift\nexec bash -c "$*"',
            "sudo": 'exec "$@"',
            "pvesh": "echo '[{\"vmid\": 101, \"type\": \"lxc\", \"node\": \"pve\", \"name\": \"db\"}]'",
            # Writes what Ansible would resolve from the example's inventory to the copy's dest.
            "ansible": 'python3 -c \'import json, sys; json.dump({"deploy_user": "deploy", '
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
        # configure: false is Terraform only: the step stops at its facts, before any ssh, pct or guest command.
        for f in (ws / "ssh-hosts", self.work / "calls", self.work / "argv"):
            f.unlink(missing_ok=True)
        (tmp / "join.json").write_text(json.dumps({"tailscale_authkey": JOIN_KEY}))
        r = bash(run, {**env, "TARGET": "backup"}, ws / "platform")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("backup is configure: false: Terraform only, no first contact", (tmp / "job.log").read_text())
        self.assertFalse((ws / "ssh-hosts").exists() or (self.work / "argv").exists())
        self.assertEqual(self.calls(), [])
        self.assertFalse((tmp / "join.json").exists())

    def test_contact_values_are_checked_before_anything_runs(self):
        bad = [contact(guest="other"), contact(site="x"), contact(kind="ct"), contact(vmid="101"), contact(tailnet_name="a b"),
               contact(deploy_user="root;x"), contact(deploy_user="root"), contact(deploy_key=f"{DEPLOY_KEY}\n{DEPLOY_KEY}"), contact(admin_keys=[]),
               contact(tailscale_version="latest"), contact(login_server="http://hs.example.com")]
        for c in bad:
            with self.subTest(c=c):
                self.setUp()
                r = self.run_fc(c)
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse((self.work / "argv").exists(), "no pct, qm or guest command ran")


    def test_what_it_writes_is_what_the_platforms_tailnet_host_writes(self):
        """The Tailscale apt source and deploy's sudoers file, against the platform's tasks (no copy: read and rendered)."""
        import jinja2
        r = self.run_fc()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        role = PLATFORM / "roles/tailnet_host/tasks"
        source = next(t for t in yaml.safe_load((role / "tailscale.yml").read_text())
                      if (t.get("ansible.builtin.copy") or {}).get("dest") == "/etc/apt/sources.list.d/tailscale.sources")
        sudo = next(t for t in yaml.safe_load((role / "base.yml").read_text())
                    if str((t.get("ansible.builtin.copy") or {}).get("dest", "")).startswith("/etc/sudoers.d/"))
        item = next(i for i in sudo["loop"] if jinja2.Template(i["user"]).render(deploy_user="deploy") == "deploy")
        env = jinja2.Environment(keep_trailing_newline=True)
        want_source = env.from_string(source["ansible.builtin.copy"]["content"]).render(
            ansible_facts={"distribution_release": "trixie"})
        want_sudo = env.from_string(sudo["ansible.builtin.copy"]["content"]).render(item={**item, "user": "deploy"})
        written = (self.root / "etc/apt/sources.list.d/tailscale.sources").read_text().replace(str(self.root), "")
        self.assertEqual(written, want_source)
        self.assertEqual(sudo["ansible.builtin.copy"]["dest"].replace("{{ item.name }}", item["name"]), "/etc/sudoers.d/20-deploy")
        self.assertEqual((self.root / "etc/sudoers.d/20-deploy").read_text(), want_sudo)


def first_contact_step():
    steps = yaml.safe_load((WF / "home-proxmox-apply.yml").read_text())["jobs"]["apply"]["steps"]
    return next(s for s in steps if s.get("id") == "first-contact")


def fixture_instance(tmp):
    """The example, plus guests of the kinds it lacks (vault: secrets: node, in the inventory with its tag) and db's tailnet
    name; its recipients are the example's node rule's."""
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
    hosts["all"]["children"]["guests"]["hosts"]["vault"] = {"tailnet_host_tag": "tag:vault"}
    hosts_file.write_text(yaml.safe_dump(hosts, sort_keys=False))
    owner, node = _VARS["sops_owner_recipient"], site["ssh_public_key"]
    (inst / "inventory/group_vars/all/node.yml").write_text("---\ndb_tailnet_hostname: pg\n")
    two = lambda k: " ".join(k.split()[:2])  # noqa: E731
    return inst, f"{two(node)},{two(owner)}"


def set_state(inst, guest, state):
    site_file = inst / "nodes/example.yml"
    site = yaml.safe_load(site_file.read_text())
    next(g for g in site["guests"] if g["name"] == guest)["state"] = state
    site_file.write_text(yaml.safe_dump(site, sort_keys=False))


def facts(inst, guest, site="example", *flags):
    r = subprocess.run([sys.executable, str(FACTS), *flags, str(inst), site, guest], env=child_env({}), capture_output=True,
                       text=True, check=False)
    return r, dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def peer(inst, environment, site, host):
    r = subprocess.run([sys.executable, str(FACTS), "--peer", str(inst), environment, site, host], env=child_env({}),
                       capture_output=True, text=True, check=False)
    return r


NO_CODE = {"code_repository": "", "code_ref": "", "code_playbook": ""}  # a guest whose plays are all here


class GuestFacts(unittest.TestCase):
    def test_guest_facts_names_the_play_of_a_guest_whose_service_has_its_own_repository(self):
        """The inventory's guest_code (repository, ref, playbook) is output as it stands, or the guest is refused."""
        good = {"repository": "o/homelab-guest-x", "ref": "a" * 64, "playbook": "x"}

        def given(code):
            d = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, d)
            inst, _ = fixture_instance(d)
            f = inst / "inventory/hosts.yml"
            hosts = yaml.safe_load(f.read_text())
            group = next(g for g in hosts["all"]["children"].values() if "app" in (g.get("hosts") or {}))
            group["hosts"]["app"] = {**(group["hosts"]["app"] or {}), "guest_code": code}
            f.write_text(yaml.safe_dump(hosts, sort_keys=False))
            return facts(inst, "app")

        r, out = given(good)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({k: out[f"code_{k}"] for k in good}, good)
        self.assertEqual(out["plays"], '["guest", "app-host"]')
        for bad in ({**good, "ref": "main"}, {**good, "ref": "a" * 39}, {**good, "repository": "homelab-guest-x"},
                    {**good, "repository": "o/x y"}, {**good, "playbook": "../x"}, {**good, "playbook": "X"},
                    {k: v for k, v in good.items() if k != "ref"}, {**good, "extra": "1"}, {**good, "ref": 1}, "o/x", [good]):
            with self.subTest(bad=bad):
                r, out = given(bad)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual((r.stdout, "guest_code" in r.stderr), ("", True))
    def test_guest_facts_outputs(self):
        with tempfile.TemporaryDirectory() as d:
            inst, recipients = fixture_instance(d)
            want = {
                "db": {"tag": "tag:db", "alias": "db", "tailnet_name": "pg", "environment": "production",
                       "plays": '["guest", "db-host"]', "configure": "true",
                       "runs": json.dumps([{"address_variable": "db_tailnet_address", "host_group": "database", "timeout_minutes": 45,
                                            "playbook": "db"}])},
                "app": {"tag": "tag:app", "alias": "app", "tailnet_name": "app", "environment": "production",
                        "plays": '["guest", "app-host"]', "configure": "true",
                        "runs": json.dumps([{"address_variable": "app_tailnet_address", "host_group": "", "timeout_minutes": 30,
                                             "playbook": "app"}])},
                "vault": {"tag": "tag:vault", "alias": "vault", "tailnet_name": "vault", "environment": "proxmox-example",
                          "plays": '["guest"]', "runs": "[]", "configure": "true"},
            }
            for guest, expected in want.items():
                with self.subTest(guest=guest):
                    r, out = facts(inst, guest)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(out, {**expected, **NO_CODE, "recipients": recipients})
                    self.assertEqual(len(r.stdout.splitlines()), 11)
            # configure: false is Terraform only: no tag, join key or play, and the site-file name.
            r, out = facts(inst, "backup")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(out, {"tag": "", "recipients": "", "alias": "", "tailnet_name": "backup", "environment": "production",
                                   "plays": "[]", "runs": "[]", **NO_CODE, "configure": "false"})
            self.assertEqual(len(r.stdout.splitlines()), 11)

    def test_guest_facts_backup_host_secrets_node(self):
        """An adopted secrets: node guest in group backups (only there) runs backup-host alone, from proxmox-<site>."""
        with tempfile.TemporaryDirectory() as d:
            inst, recipients = fixture_instance(d)
            site_file = inst / "nodes/example.yml"
            site = yaml.safe_load(site_file.read_text())
            site["guests"].append({"name": "vault2", "kind": "vm", "vmid": 134, "adopted": True, "secrets": "node"})
            site_file.write_text(yaml.safe_dump(site, sort_keys=False))
            hosts = yaml.safe_load((inst / "inventory/hosts.yml").read_text())
            hosts["all"]["children"]["backups"] = {"hosts": {"vault2": {"tailnet_host_tag": "tag:backup"}}}
            (inst / "inventory/hosts.yml").write_text(yaml.safe_dump(hosts, sort_keys=False))
            r, out = facts(inst, "vault2")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(out, {"tag": "tag:backup", "recipients": recipients, "alias": "vault2", "tailnet_name": "vault2",
                                   "environment": "proxmox-example", "plays": '["backup-host"]', "runs": "[]", **NO_CODE, "configure": "true"})
            r, _ = facts(inst, "vault2", "example", "--first-contact")
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            self.assertIn("vault2 is adopted", r.stderr)
            r = peer(inst, "proxmox-example", "example", "vault2")
            self.assertEqual((r.returncode, r.stdout), (0, "name=vault2\n"), r.stderr)

    def test_guest_facts_refuses_retired(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            hosts = yaml.safe_load((inst / "inventory/hosts.yml").read_text())
            hosts["all"]["children"]["guests"]["hosts"]["backup"] = {}
            (inst / "inventory/hosts.yml").write_text(yaml.safe_dump(hosts))
            for guest, why in (("old", "retired"), ("legacy", "unmanaged"), ("stray", "not in the inventory"),
                               ("backup", "configure: false but is in the inventory"), ("nobody", "not a guest"),
                               ("x;y", "not a plain name")):
                with self.subTest(guest=guest):
                    r, _ = facts(inst, guest)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertEqual(r.stdout, "", "nothing reaches the job's outputs")
                    self.assertIn(why, r.stderr)

    def test_guest_facts_refuses_down(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            for state, refused in (("down", True), ("up", False)):
                set_state(inst, "vault", state)
                for flags in ((), ("--first-contact",)):
                    with self.subTest(state=state, flags=flags):
                        r, _ = facts(inst, "vault", "example", *flags)
                        self.assertEqual(r.returncode != 0, refused, r.stderr)
                        if refused:
                            self.assertEqual(r.stdout, "", "nothing reaches the job's outputs")
                            self.assertIn("state: down", r.stderr)

    def test_marker_removed_after_destroy(self):
        """After the apply, home-proxmox-apply.yml forgets the first contact of each guest set down, on every host of the site."""
        steps = yaml.safe_load((WF / "home-proxmox-apply.yml").read_text())["jobs"]["apply"]["steps"]
        (step,) = [s for s in steps if "summary.py down" in s.get("run", "")]
        applied = next(i for i, s in enumerate(steps) if 'tf-run.sh "$SITE" apply' in s.get("run", ""))
        self.assertGreater(steps.index(step), applied)
        self.assertEqual(step.get("if"), "inputs.target_guest == ''")
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            set_state(inst, "vault", "down")
            ws = Path(d)
            (ws / "platform").mkdir()
            (ws / "home").symlink_to(ROOT)
            (ws / "bin").mkdir()
            (ws / "bin/ssh").write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$WS/ssh.log"\n')
            (ws / "bin/ssh").chmod(0o755)
            (ws / "rt").mkdir()
            (ws / "rt/addresses.json").write_text('{"pve": "100.64.0.20", "pve-b": "100.64.0.21"}')
            env = {"WS": str(ws), "SITE": "example", "HOSTS": "pve pve-b", "RUNNER_TEMP": str(ws / "rt"),
                   "PLATFORM_INSTANCE_DIR": str(inst), "PATH": f"{ws / 'bin'}:{caller_path()}"}
            r = bash(step["run"], env, ws / "platform")
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = (ws / "ssh.log").read_text().splitlines()
            self.assertEqual(len(calls), 2, calls)
            for call, address in zip(calls, ("100.64.0.20", "100.64.0.21")):
                self.assertTrue(call.endswith(f"homelab@{address} sudo rm -f /var/lib/homelab/first-contact/vault.130.done"), call)

    def test_no_invented_tag_every_guest_names_its_own(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            hosts = yaml.safe_load((inst / "inventory/hosts.yml").read_text())
            del hosts["all"]["children"]["guests"]["hosts"]["vault"]["tailnet_host_tag"]
            (inst / "inventory/hosts.yml").write_text(yaml.safe_dump(hosts))
            r, _ = facts(inst, "vault")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("vault has no tailnet_host_tag", r.stderr)

    def test_group_vars_as_a_directory_or_a_file(self):
        for form in ("guests/tags.yml", "guests.yml"):
            with self.subTest(form=form), tempfile.TemporaryDirectory() as d:
                inst, _ = fixture_instance(d)
                hosts = yaml.safe_load((inst / "inventory/hosts.yml").read_text())
                del hosts["all"]["children"]["guests"]["hosts"]["vault"]["tailnet_host_tag"]
                (inst / "inventory/hosts.yml").write_text(yaml.safe_dump(hosts))
                f = inst / "inventory/group_vars" / form
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("---\ntailnet_host_tag: tag:guest\n")
                r, out = facts(inst, "vault")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(out["tag"], "tag:guest")
                r, out = facts(inst, "db")  # its host var wins over the group's
                self.assertEqual((r.returncode, out.get("tag")), (0, "tag:db"), r.stderr)
        for form in ("guests.yml", "guests.yaml", "guests.json", "guests/a/b.yml"):  # and as Ansible reads them
            with self.subTest(form=form), tempfile.TemporaryDirectory() as d:
                inst, _ = fixture_instance(d)
                f = inst / "inventory/group_vars" / form
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text('{"db_tailnet_hostname": "pg-' + f.suffix[1:] + '"}\n')
                _, out = facts(inst, "app")
                self.assertEqual(out["tailnet_name"], "app")
                self.assertEqual(inventory_render(inst, "db", "{{ db_tailnet_hostname }}"), f"pg-{f.suffix[1:]}")
                r = peer(inst, "production", "", "db")
                self.assertEqual(r.stdout, f"name=pg-{f.suffix[1:]}\n", r.stderr)
        with tempfile.TemporaryDirectory() as d:  # all/ beside all.yml: Ansible reads the directory only
            inst, _ = fixture_instance(d)
            (inst / "inventory/group_vars/all.yml").write_text("---\ndb_tailnet_hostname: ignored\n")
            self.assertEqual(inventory_render(inst, "db", "{{ db_tailnet_hostname }}"), "pg")
            r, out = facts(inst, "db")
            self.assertEqual((r.returncode, out.get("tailnet_name")), (0, "pg"), r.stderr)
        with tempfile.TemporaryDirectory() as d:  # host_vars/<host>.yml beside hosts.yml
            inst, _ = fixture_instance(d)
            (inst / "inventory/host_vars").mkdir()
            (inst / "inventory/host_vars/vault.yml").write_text("---\ntailnet_host_tag: tag:vault-file\n")
            self.assertEqual(inventory_render(inst, "vault", "{{ tailnet_host_tag }}"), "tag:vault-file")
            r, out = facts(inst, "vault")
            self.assertEqual((r.returncode, out.get("tag")), (0, "tag:vault-file"), r.stderr)

    def test_first_contact_refuses_an_adopted_guest(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            r, out = facts(inst, "db")  # adopted in the example: its facts are fine
            self.assertEqual(r.returncode, 0, r.stderr)
            r, _ = facts(inst, "db", "example", "--first-contact")
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            self.assertIn("db is adopted", r.stderr)
            r, out = facts(inst, "vault", "example", "--first-contact")
            self.assertEqual((r.returncode, out.get("alias")), (0, "vault"), r.stderr)
            r, _ = facts(inst, "backup", "example", "--first-contact")
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            self.assertIn("backup is configure: false: Terraform only, no first contact", r.stderr)
        self.assertIn('guest-facts.py --first-contact "$PLATFORM_INSTANCE_DIR" "$SITE" "$TARGET"', first_contact_step()["run"])

    def test_the_apply_job_refuses_first_contact_before_any_secret(self):
        """A configure: false or adopted target stops the apply job before its join file could be decrypted."""
        steps = yaml.safe_load((WF / "home-proxmox-apply.yml").read_text())["jobs"]["apply"]["steps"]
        (early,) = [s for s in steps if "guest-facts.py --first-contact" in s.get("run", "") and s.get("id") != "first-contact"]
        first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
        decrypt = next(i for i, s in enumerate(steps) if "join.json" in s.get("run", ""))
        self.assertLess(steps.index(early), min(first_secret, decrypt))
        self.assertEqual(early["if"], "inputs.first_contact")
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            Path(d, "platform").mkdir()
            Path(d, "home").symlink_to(ROOT)
            for target, rc, why in (("vault", 0, ""), ("backup", 1, "configure: false"), ("db", 1, "adopted")):
                with self.subTest(target=target):
                    r = bash(early["run"], {"SITE": "example", "TARGET": target, "PLATFORM_INSTANCE_DIR": str(inst)}, Path(d, "platform"))
                    self.assertEqual(r.returncode != 0, rc == 1, r.stderr)
                    self.assertIn(why, r.stderr)

    def test_the_peer_is_the_name_the_host_joined_as_and_the_environment_its_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            for environment, site, host, name in (("production", "", "db", "pg"), ("production", "", "", "pg"),
                                                  ("production", "", "app", "app"), ("proxmox-example", "example", "vault", "vault")):
                with self.subTest(environment=environment, host=host):
                    r = peer(inst, environment, site, host)
                    self.assertEqual((r.returncode, r.stdout), (0, f"name={name}\n"), r.stderr)
                    _, out = facts(inst, host or "db")
                    self.assertEqual(out["tailnet_name"], name, "the facts and the runner's lookup agree")
            for environment, site, host, why in (
                    ("production", "", "vault", "secrets: node guest of nodes/example.yml: run it with environment proxmox-example"),
                    ("proxmox-example", "example", "db", "proxmox-example runs only a secrets: node guest of nodes/example.yml"),
                    ("proxmox-example", "example", "edge-01", "runs only a secrets: node guest"),
                    ("proxmox-other", "example", "vault", "neither production nor proxmox-<site>"),
                    ("production", "", "nobody", "nobody is not in the inventory")):
                with self.subTest(environment=environment, host=host):
                    r = peer(inst, environment, site, host)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertEqual(r.stdout, "")
                    self.assertIn(why, r.stderr)

    def test_the_plays_join_as_the_name_the_facts_give(self):
        """Each play's tailnet_host_hostname, rendered for its host, is guest-facts' tailnet name."""
        with tempfile.TemporaryDirectory() as d:
            inst, _ = fixture_instance(d)
            guest = yaml.safe_load((ROOT / "roles/guest/tasks/main.yml").read_text())
            db = yaml.safe_load((ROOT / "roles/db_host/tasks/main.yml").read_text())
            app = yaml.safe_load((ROOT / "playbooks/app.yml").read_text())

            def hostname(tasks):
                return next(t["vars"]["tailnet_host_hostname"] for t in walk_tasks(tasks)
                            if (t.get("ansible.builtin.import_role") or {}).get("name") == "tailnet_host")
            for host, expr in (("db", hostname(guest)), ("vault", hostname(guest)), ("app", hostname(guest)),
                               ("db", hostname(db)), ("app", hostname(app))):
                with self.subTest(host=host, expr=expr):
                    _, out = facts(inst, host)
                    self.assertEqual(inventory_render(inst, host, expr), out["tailnet_name"])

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
    steps = yaml.safe_load((WF / (PLAY_WF if name in GUEST_PLAYS else name)).read_text())["jobs"]["run"]["steps"]
    return next(s for s in steps if s.get("name", "").startswith(prefix) or prefix in s.get("run", ""))


def bash(script, env, cwd):
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], cwd=cwd, env=child_env(env),
                          capture_output=True, text=True, check=False)


class NodeEnvironment(unittest.TestCase):
    """The guest plays in production (deploy key, tag:ci) or in proxmox-<site> (node key, tag:ci-<site>, own secrets)."""

    def test_node_secrets_uses_node_env(self):
        site_key = yaml.safe_load((EXAMPLE / "nodes/example.yml").read_text())["ssh_public_key"]
        for name, play in ((p, p) for p in GUEST_PLAYS):
            creds = step_named(name, "Credentials")
            self.assertEqual((creds["uses"], creds["with"]["ssh_key"]), (
                "./home/.github/actions/credentials",
                "${{ inputs.environment == 'production' && secrets.DEPLOY_SSH_KEY || secrets.NODE_SSH_KEY }}"))
            self.assertNotIn("run", creds)
            peer_step = step_named(name, "guest-facts.py --peer")
            join, play_step = step_named(name, "Join the tailnet"), step_named(name, "ansible-playbook")
            self.assertEqual(join["env"], {"PEER": "${{ steps.peer.outputs.name }}"})
            # db joined as db_tailnet_hostname (pg): the runner looks it up by that name, not by its inventory name.
            for environment, host, ts_want in (
                    ("production", "db", ["up", "ci", "pg"]), ("production", "app", ["up", "ci", "app"]),
                    ("proxmox-example", "vault", ["up", "key", "secrets/nodes/example/ci-authkey.sops.yaml", "tailscale_authkey",
                                                  "vault"])):
                with self.subTest(name=name, environment=environment, host=host), tempfile.TemporaryDirectory() as d:
                    inst, _ = fixture_instance(d)
                    plat = Path(d, "platform")
                    (plat / "scripts").mkdir(parents=True)
                    Path(d, "home").symlink_to(ROOT)
                    (plat / "scripts/instance.sh").write_text(f'EDGE_SECRETS_DIR="{d}/inst/secrets"\n')
                    (plat / "scripts/runner-tailnet.sh").write_text('#!/bin/sh\necho "$*" > "$TS_ARGS"\n')
                    (plat / "scripts/runner-tailnet.sh").chmod(0o755)
                    Path(d, "inst/secrets/nodes/example").mkdir(parents=True, exist_ok=True)
                    Path(d, "inst/secrets/nodes/example/ci-authkey.sops.yaml").write_text("x: y\n")
                    Path(d, "inst/secrets/ci-authkey.sops.yaml").write_text("x: y\n")
                    bin_dir = Path(d, "bin")
                    bin_dir.mkdir()
                    (bin_dir / "ansible-playbook").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                    (bin_dir / "ansible-playbook").chmod(0o755)
                    env = {"ENVIRONMENT": environment, "SITE": "example" if environment != "production" else "", "HOST": host,
                           "MODE": "converge", "PLATFORM_INSTANCE_DIR": str(inst), "RUNNER_TEMP": d, "TS_ARGS": str(Path(d, "ts")),
                           "ARGS_FILE": str(Path(d, "args")), "PATH": f"{bin_dir}:{caller_path()}",
                           "GITHUB_OUTPUT": str(Path(d, "output")), "PEER_IP": "100.64.0.9", **play_env(name)}
                    r = bash(peer_step["run"], env, plat)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    (out,) = Path(d, "output").read_text().splitlines()
                    r = bash(join["run"], {**env, "PEER": out.removeprefix("name=")}, plat)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(Path(d, "ts").read_text().split(), ts_want)
                    r = bash(play_step["run"], env, plat)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    args = Path(d, "args").read_text().splitlines()
                    self.assertEqual(args[0], f"../home/playbooks/{play}.yml")
                    node_vars = [a[1:] for a in args if a.startswith("@") and a.endswith("node-vars.json")]
                    if environment == "production":
                        self.assertEqual(node_vars, [])
                    else:
                        self.assertEqual(json.loads(Path(node_vars[0]).read_text()),
                                         {"secrets_load_files": [f"nodes/example/guests/{host}.sops.yaml"],
                                          "deploy_authorized_key": site_key})
                    self.assertEqual(args[args.index("--limit") + 1], host)
            # The environment must match the guest's secrets, before any secret is read.
            steps = yaml.safe_load((WF / PLAY_WF).read_text())["jobs"]["run"]["steps"]
            first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
            self.assertLess(steps.index(peer_step), first_secret)
            for environment, site, host in (("production", "", "vault"), ("proxmox-example", "example", "db")):
                with self.subTest(name=name, refused=(environment, host)), tempfile.TemporaryDirectory() as d:
                    inst, _ = fixture_instance(d)
                    Path(d, "platform").mkdir()
                    Path(d, "home").symlink_to(ROOT)
                    r = bash(peer_step["run"], {"ENVIRONMENT": environment, "SITE": site, "HOST": host, "PLATFORM_INSTANCE_DIR": str(inst),
                                                "GITHUB_OUTPUT": str(Path(d, "output"))}, Path(d, "platform"))
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("secrets: node guest", r.stderr)
                    self.assertEqual(Path(d, "output").read_text() if Path(d, "output").exists() else "", "")

    def test_the_environment_is_production_or_the_sites_and_checked_before_any_secret(self):
        for name in GUEST_PLAYS:
            steps = yaml.safe_load((WF / PLAY_WF).read_text())["jobs"]["run"]["steps"]
            at = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("The inputs"))
            first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
            self.assertLess(at, first_secret)
            cases = (("production", "", "", 0), ("production", "", "vault", 0), ("proxmox-example", "example", "vault", 0),
                     ("proxmox-example", "example", "", 1), ("proxmox-example", "other", "vault", 1),
                     ("proxmox-other", "other", "vault", 1), ("staging", "", "vault", 1), ("proxmox-", "", "vault", 1),
                     ("production", "", "a b", 1), ("production", "", "-x", 1))
            for environment, site, host, rc in cases:
                if name != "db" and not host and rc == 0:
                    rc = 1  # one guest per run: the play reaches it by the address the runner looks up
                with self.subTest(name=name, environment=environment, site=site, host=host), tempfile.TemporaryDirectory() as d:
                    shutil.copytree(EXAMPLE, Path(d, "inst"))
                    env = {"ENVIRONMENT": environment, "SITE": site, "HOST": host, "PLATFORM_INSTANCE_DIR": str(Path(d, "inst")),
                           **play_env(name)}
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
        self.assertEqual(set(rendered), {"tailscale", *versions["docker_packages_debian13"], *db_holds, "mesa-vulkan-drivers"})
        self.assertEqual(rendered["mesa-vulkan-drivers"], pins["llm_mesa_vulkan_package_version"])
        self.assertEqual(rendered["tailscale"], versions["tailscale_package_version"])
        self.assertEqual(rendered["pgbouncer"], pins["db_pgbouncer_package_version"])

    def test_update_mode_runs_the_update_play_limited(self):
        for name, play in ((p, p) for p in GUEST_PLAYS):
            s = step_named(name, "ansible-playbook")
            for host, limit in (("vault", "vault"), ("", "database")):
                if not host and name != "db":
                    continue
                with self.subTest(name=name, host=host), tempfile.TemporaryDirectory() as d:
                    bin_dir = Path(d, "bin")
                    bin_dir.mkdir()
                    (bin_dir / "ansible-playbook").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                    (bin_dir / "ansible-playbook").chmod(0o755)
                    env = {"ENVIRONMENT": "production", "SITE": "", "HOST": host, "MODE": "update", "RUNNER_TEMP": d,
                           "ARGS_FILE": str(Path(d, "args")), "PATH": f"{bin_dir}:{caller_path()}",
                           "PEER_IP": "100.64.0.9", **play_env(name)}
                    r = bash(s["run"], env, d)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    args = Path(d, "args").read_text().splitlines()
                    self.assertEqual(args[0], "../home/playbooks/guest-update.yml")
                    self.assertNotIn("--check", args)
                    self.assertEqual(args[args.index("--limit") + 1], limit)
        play = yaml.safe_load((ROOT / "playbooks/guest-update.yml").read_text())[-1]
        self.assertEqual(play["hosts"], "guests:database:apps:backups")

    def test_a_needed_reboot_reaches_the_summary(self):
        tasks = yaml.safe_load((ROOT / "roles/guest/tasks/update.yml").read_text())
        report = [t for t in tasks if "guest_update_report_dir" in yaml.safe_dump(t)]
        self.assertEqual([next(iter(t.keys() & {"ansible.builtin.file", "ansible.builtin.copy"})) for t in report],
                         ["ansible.builtin.file", "ansible.builtin.copy"])
        with tempfile.TemporaryDirectory() as d:
            # The role's own task, run on this machine for two hosts: one needs a reboot, one does not.
            Path(d, "hosts").write_text("db ansible_connection=local\nvault ansible_connection=local\n")
            play = [{"hosts": "all", "gather_facts": False, "tasks": [
                {"ansible.builtin.set_fact": {"_guest_reboot": {"stat": {"exists": "{{ inventory_hostname == 'db' }}"}}}},
                *report]}]
            Path(d, "p.yml").write_text(yaml.safe_dump(play))
            r = subprocess.run(["ansible-playbook", "-i", str(Path(d, "hosts")), str(Path(d, "p.yml")), "-e",
                                f"guest_update_report_dir={d}/reboot-required", "-e", "ansible_python_interpreter=" + sys.executable],
                               env=child_env({"ANSIBLE_NOCOLOR": "1"}), capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(sorted(p.name for p in Path(d, "reboot-required").iterdir()), ["db"])
        for name in (PLAY_WF,):
            steps = yaml.safe_load((WF / name).read_text())["jobs"]["run"]["steps"]
            summary = next(s for s in steps if "GITHUB_STEP_SUMMARY" in s.get("run", ""))
            self.assertEqual(summary["if"], "always() && inputs.mode == 'update'")
            self.assertGreater(steps.index(summary), steps.index(step_named(name, "ansible-playbook")))
            self.assertIn('report=(-e "guest_update_report_dir=$RUNNER_TEMP/reboot-required")', step_named(name, "ansible-playbook")["run"])
            for found, want in (([], "No host reported a pending reboot.\n"),
                                (["db", "vault"], "- db needs a reboot (/var/run/reboot-required); nothing rebooted it.\n"
                                                  "- vault needs a reboot (/var/run/reboot-required); nothing rebooted it.\n")):
                with self.subTest(name=name, found=found), tempfile.TemporaryDirectory() as d:
                    Path(d, "reboot-required").mkdir()
                    for h in found:
                        Path(d, "reboot-required", h).write_text("reboot-required\n")
                    r = bash(summary["run"], {"RUNNER_TEMP": d, "GITHUB_STEP_SUMMARY": str(Path(d, "summary"))}, d)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(Path(d, "summary").read_text(), "### Update\n" + want)


def walk_tasks(doc):
    for t in doc if isinstance(doc, list) else []:
        if isinstance(t, dict):
            yield t
            for k in ("tasks", "pre_tasks", "roles", "block", "rescue", "always"):
                yield from walk_tasks(t.get(k))


def inventory_render(inst, host, expression):
    """A Jinja expression as Ansible renders it for one host of the instance's inventory."""
    with tempfile.TemporaryDirectory() as d:
        out = Path(d, "out")
        play = [{"hosts": host, "gather_facts": False, "connection": "local", "tasks": [
            {"ansible.builtin.copy": {"dest": str(out), "content": expression}, "delegate_to": "localhost"}]}]
        Path(d, "p.yml").write_text(yaml.safe_dump(play))
        r = subprocess.run(["ansible-playbook", "-i", str(inst / "inventory/hosts.yml"), str(Path(d, "p.yml"))],
                           env=child_env({"ANSIBLE_NOCOLOR": "1"}), capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        return out.read_text()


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
