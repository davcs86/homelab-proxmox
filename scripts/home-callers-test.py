#!/usr/bin/env python3
"""Checks the home side's reusable workflows: three trees (the caller's instance, the home repository at the commit its
caller pins, the platform at the commit the caller's platform callers pin), the mode check before any secret, check mode
that changes nothing, shared roles that come from the platform, and home-check, which holds no secret and runs
compat-check.py with the platform's tags. Needs the platform checked out beside this repository."""
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import caller_path, child_env, isolate  # noqa: E402

isolate()  # in-process production code starts its children under the allow-list

WF = ROOT / ".github/workflows"
PLAY_WF, BACKUP_WF = "home-play.yml", "home-backup-host.yml"
HOME = (PLAY_WF, BACKUP_WF)  # the workflows whose job reaches a guest
# {a guest play: what its caller passes home-play.yml besides the inputs every play takes} (README)
PLAYS = {"db": {"playbook": "db", "address_variable": "db_tailnet_address", "host_group": "database", "timeout_minutes": 45},
         "app": {"playbook": "app", "address_variable": "app_tailnet_address"}, "guest": {"playbook": "guest"},
         "llm": {"playbook": "llm"}, "print": {"playbook": "print"}, "memory": {"playbook": "memory"},
         "service-vm": {"playbook": "service-vm"}}
PLAY_INPUTS = {"playbook": ("string", True, None), "address_variable": ("string", False, "ansible_host"),
               "host_group": ("string", False, ""), "timeout_minutes": ("number", False, 30),
               "code_repository": ("string", False, ""), "code_ref": ("string", False, "")}


def play_env(play):
    """What home-play.yml's jobs read of the inputs a play's caller passes it."""
    given = {k: default for k, (_, _, default) in PLAY_INPUTS.items()} | play
    return {"PLAY": given["playbook"], "ADDRESS": given["address_variable"], "GROUP": given["host_group"],
            "CODE_REPOSITORY": given["code_repository"], "CODE_REF": given["code_ref"]}


def guest_runs():
    """(label, workflow, playbook, address variable, the job's own environment) of every play a guest workflow runs."""
    return [(name, PLAY_WF, play["playbook"], play_env(play)["ADDRESS"], play_env(play)) for name, play in PLAYS.items()] + [
        (BACKUP_WF, BACKUP_WF, "backup", "ansible_host", {})]


PROXMOX = "home-proxmox-host.yml"
PLAN_WF, APPLY_WF = "home-proxmox-plan.yml", "home-proxmox-apply.yml"
UPGRADE = "home-proxmox-upgrade.yml"
BUMP = "home-bump-proxmox.yml"  # its own suite: scripts/bump-proxmox-test.py
CHECK_WF = "home-check.yml"
FACTS_WF = "home-guest-facts.yml"
GUEST_WF = "home-guest.yml"  # every play a guest's groups give it, each through home-play.yml
DRIFT_WF = "platform-drift.yml"
HOST_GROUP = "home-host/"  # a production host's concurrency group, before the host's name
FIRST_JOBS = ("confirm", "inputs", "ref")  # no environment, no secret: what the job after them needs
# The caller's ref against allowed_refs: the first step of the first job of every workflow that reads a secret.
REF_STEP, REF_INPUT = "The caller's ref is one allowed_refs admits", {"type": "string", "default": "refs/heads/main"}
REF_GUARDED = {"home-play.yml": "inputs", "home-guest.yml": "ref", "home-backup-host.yml": "ref", "home-bump-proxmox.yml": "ref", "home-proxmox-apply.yml": "ref",
               "home-proxmox-host.yml": "confirm", "home-proxmox-plan.yml": "inputs", "home-proxmox-upgrade.yml": "confirm"}
SETUP = "./platform/.github/actions/setup"  # the platform's controller setup; its `requirements` input defaults to deploy
def checkout_pin():
    """The one commit every checkout in this repository's workflows is pinned to; a bump moves them together."""
    pins = set(re.findall(r"uses: (actions/checkout@[0-9a-f]{40})\b", "".join(p.read_text() for p in sorted(WF.glob("*.yml")))))
    if len(pins) != 1:
        raise AssertionError(f"the workflows pin actions/checkout at {len(pins)} commits, not one: {sorted(pins)}")
    return pins.pop()


CHECKOUT = checkout_pin()
NOT_RUN_BY_CI = {}  # {a scripts/ or tests/ suite ci.yml does not run: why}
NOT_DRIFT = "${{ !inputs.platform_sha }}"  # ci.yml called by platform-drift.yml runs at another platform commit
SHARED_STEP = "The example's files shared with the platform's example equal them at ci_platform_sha"
# ci.yml's verdict job (the platform's scripts/ci-verdict.sh) says what a run has to run; each job reads one answer.
RUN, FULL = "needs.verdict.outputs.run == 'true'", "needs.verdict.outputs.full == 'true'"
OWN_FULL = "${{ needs.verdict.outputs.full == 'true' && !inputs.platform_sha }}"
RECORD = "${{ needs.verdict.outputs.run == 'true' && needs.verdict.outputs.full == 'true' && !inputs.platform_sha }}"
LIGHT = ("lint", "unit", "history-scan")  # these read the documentation, so only a tree that already passed skips them
HEAVY = ("platform-home-on", "caddy")
OWN = ("home-check", "terraform")  # never in a run platform-drift.yml calls: they test nothing of its platform
DOCS = "docs/ README.md CLAUDE.md"
CI_CONCURRENCY = {"group": "${{ github.workflow }}-${{ github.event.pull_request.number || github.sha }}",
                  "cancel-in-progress": "${{ github.event_name == 'pull_request' }}"}
CALLER_REF = "${{ inputs.checkout == 'main' && 'main' || inputs.checkout == 'sha' && github.sha || 'checkout-is-not-sha-or-main' }}"
TREES = [{"ref": CALLER_REF, "persist-credentials": False},
         {"repository": "${{ job.workflow_repository || github.repository }}", "ref": "${{ job.workflow_sha || 'unresolved-home-commit' }}",
          "path": "home", "persist-credentials": False},
         {"repository": "${{ inputs.platform_repository }}", "ref": "${{ inputs.platform_ref }}", "path": "platform",
          "persist-credentials": False}]
MODE_STEP = "The mode is check or converge"
GUEST_MODE_STEP = "The mode is check, converge or update"
PIN_STEP = "The platform is named by repository and full commit SHA"
ACTIONS = ROOT / ".github/actions"  # this repository's composite actions, used from home/ once it is checked out
PIN_ACTION, CREDENTIALS_ACTION = "./home/.github/actions/platform-pin", "./home/.github/actions/credentials"
# Step 2 of every job that checks the platform out: after this repository's checkout (the action's), before the platform's.
SITE_HOSTS_ACTION, TAILNET_ACTION, IMPORTS_ACTION = (f"./home/.github/actions/{a}" for a in ("site-hosts", "tailnet-join", "imports-hold-root-only"))
STEP_ACTIONS = {  # the steps the Terraform jobs share, each one action: what a job passes it
    SITE_HOSTS_ACTION: {"site": "${{ inputs.site }}"},
    TAILNET_ACTION: {"site": "${{ inputs.site }}", "hosts": "${{ steps.site.outputs.hosts }}"},
    IMPORTS_ACTION: {"site": "${{ inputs.site }}", "tf_host": "${{ steps.site.outputs.tf_host }}"},
}
PIN = {"name": PIN_STEP, "uses": PIN_ACTION, "with": {"repository": "${{ inputs.platform_repository }}", "ref": "${{ inputs.platform_ref }}"}}
CREDENTIALS_STEP = "Credentials (files only, never echoed)"
NODE_KEYS = {"ssh_key": "${{ secrets.NODE_SSH_KEY }}", "sops_key": "${{ secrets.SOPS_AGE_SSH_PRIVATE_KEY }}"}
GUEST_KEYS = NODE_KEYS | {"ssh_key": "${{ inputs.environment == 'production' && secrets.DEPLOY_SSH_KEY || secrets.NODE_SSH_KEY }}"}
HOME_ROLES = {"db_host", "app_host", "pve_host", "guest", "contained_guest", "llm_host", "print_host",
              "memory_host"}
HOME_FILES = ["playbooks/db.yml", "playbooks/app.yml", "playbooks/proxmox-host.yml", "playbooks/guest.yml",
              "playbooks/guest-update.yml", "playbooks/llm.yml", "playbooks/backup.yml",
              "playbooks/print.yml", "playbooks/memory.yml", "playbooks/service-vm.yml"]
INSTANCE_CHECK = "../../platform/playbooks/instance-check.yml"
PLATFORM_VARS = "-e @playbooks/group_vars/all/versions.yml -e @playbooks/group_vars/all/instance.yml"
TASK_LISTS = ("pre_tasks", "tasks", "post_tasks", "handlers")
MODULE_KEYS = {"ansible.builtin.command", "ansible.builtin.shell", "ansible.builtin.raw", "ansible.builtin.script", "command",
               "shell", "raw", "script", "action", "local_action"}
D = "roles/db_host/tasks/{}.yml".format
P = "roles/pve_host/tasks/{}.yml".format
L = "roles/llm_host/tasks/{}.yml".format
R = "roles/print_host/tasks/{}.yml".format
M = "roles/memory_host/tasks/{}.yml".format
OLLAMA_TAGS = "/usr/local/bin/ollama list"
VERIFIERS = ("SELECT rolname, rolpassword FROM pg_authid WHERE rolname IN ({% for w in db_workloads %}'{{ w.role }}'"
             "{{ ', ' if not loop.last }}{% endfor %}) ORDER BY 1;")
# The only tasks check mode runs for real: each reviewed read-only; later tasks and templates read their results.
PROBES = {
    (D("main"), "Tailnet address of this host"): ("tailscale ip -4", None),
    (D("archive"), "What the repository on the edge says about the stanza"):
        ("pgbackrest --stanza={{ pgbackrest_stanza }} --output=json info", None),
    (D("postgres"), "Resolve the app and admin devices on the tailnet"): ("tailscale ip -4 {{ item }}", None),
    (D("workloads"), "Can each role log in with its password"):
        ("psql -X -tA -h 127.0.0.1 -U {{ item.role | quote }} -d {{ item.database | quote }} -c 'SELECT 1'", None),
    (D("workloads"), "SCRAM verifiers of the pooled roles"): ("psql -X -tA -F ' ' -d postgres -f -", VERIFIERS),
    (D("verify"), "Settings that matter, as the server sees them"):
        ("psql -X -tA -d postgres -c \"SELECT current_setting('ssl'), current_setting('max_locks_per_transaction'), "
         "current_setting('server_encoding'), (SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL)\"", None),
    ("roles/app_host/tasks/verify.yml", "Compose version"): ("docker compose version --short", None),
    ("roles/contained_guest/tasks/main.yml", "The table is loaded"): ("nft list table inet homelab", None),
    (L("main"), "This guest's tailnet address"): ("tailscale ip -4", None),
    (L("models"), "Ollama answers on the tailnet address"): (OLLAMA_TAGS, None),
    (L("models"), "The models Ollama holds now"): (OLLAMA_TAGS, None),
    (L("models"), "Ollama sees the GPU through the render node"):
        ("journalctl -u ollama.service -b --no-pager -o cat --grep library=Vulkan -n 1", None),
    (L("models"), "Nothing of Ollama listens off the tailnet address"): ("ss -ltnH", None),
    (M("main"), "This guest's tailnet address"): ("tailscale ip -4", None),
    (M("main"), "The LLM guest's tailnet address"): ("tailscale ip -4 {{ memory_llm_host }}", None),
    (M("main"), "The database host's tailnet address"): ("tailscale ip -4 {{ memory_db_host }}", None),
    (M("main"), "Images the VM holds"): ("docker image inspect --format {{ '{{' }}.Id{{ '}}' }} {{ item }}", None),
    (M("main"), "Embedding models the project holds"): ("docker exec memory-embed ollama list", None),
    (R("main"), "This guest's tailnet address"): ("tailscale ip -4", None),
    (R("verify"), "What listens"): ("ss -ltnH", None),
    (P("preflight"), "Where the root filesystem is mounted from"): ("findmnt -n -o SOURCE,FSTYPE /", None),
    (P("preflight"), "Storage definitions"): ("pvesh get /storage --output-format json", None),
    (P("preflight"), "Guests and templates"): ("pvesh get /cluster/resources --type vm --output-format json", None),
    (P("preflight"), "Listening TCP sockets"): ("ss -ltnH", None),
    (P("token"), "Users and their tokens"): ("pvesh get /access/users --full 1 --output-format json", None),
    (P("token"), "Roles"): ("pvesh get /access/roles --output-format json", None),
    (P("token"), "ACL entries"): ("pvesh get /access/acl --output-format json", None),
    (P("token"), "What the user may do"): ("pvesh get /access/permissions --userid terraform@pve --output-format json", None),
    (P("token"), "What its token may do"):
        ("pvesh get /access/permissions --userid terraform@pve!homelab --output-format json", None),
    (P("packages"), "Tailscale's version and selection"): ("dpkg-query -W -f='${Version} ${db:Status-Want}' tailscale", None),
    (P("packages"), "Tailscale's state"): ("tailscale status --json", None),
    (P("storage"), "Backup jobs"): ("pvesh get /cluster/backup --output-format json", None),
    (P("zfs"), "Kernels Proxmox boots"): ("proxmox-boot-tool kernel list", None),
    (P("templates"), "Their configuration"):
        ("pvesh get /nodes/{{ _vm.node | quote }}/qemu/{{ item.vmid | int }}/config --output-format json", None),
}


def walk(tasks):
    for t in tasks:
        yield t
        for k in ("block", "rescue", "always"):
            yield from walk(t.get(k) or [])


def workflow(name):
    """The workflow, each step that uses one of STEP_ACTIONS carrying that action's run text too: what is asserted of a
    job's commands holds for the ones an action runs for it."""
    doc = yaml.safe_load((WF / name).read_text())
    for j in doc["jobs"].values():
        for s in j.get("steps", []):
            if s.get("uses") in STEP_ACTIONS:
                s["run"] = action(s["uses"])[1]["run"]
    return doc


def job(name):
    """A workflow's one job that reaches a host; `confirm` and `inputs`, which check a typed name or the inputs before
    it with no environment, are not it."""
    (only,) = [j for k, j in workflow(name)["jobs"].items() if k not in FIRST_JOBS]
    return only


def step(name, title):
    return next(s for s in job(name)["steps"] if s.get("name") == title)


def play_step(name):
    return next(s for s in job(name)["steps"] if "ansible-playbook" in s.get("run", ""))


def action(use):
    """(the action's document, its one step) for a `uses:` of one of this repository's actions."""
    doc = yaml.safe_load((ACTIONS / use.removeprefix("./home/.github/actions/") / "action.yml").read_text())
    (only,) = doc["runs"]["steps"]
    return doc, only


def action_argv(use):
    """A composite action's run: step names its shell itself; bash there is bash with pipefail, as in a job."""
    _, s = action(use)
    return github_shell({}, {}, s)


def github_shell(doc, job_, s):
    """The command GitHub runs a run: step with: an explicit `shell: bash` (the step's, the job's or the workflow's
    default) adds pipefail; no shell at all is `bash -e`, without it."""
    shells = [s.get("shell")] + [(x.get("defaults") or {}).get("run", {}).get("shell") for x in (job_, doc)]
    shell = next((x for x in shells if x is not None), None)
    if shell == "bash":
        return ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", s["run"]]
    if shell is None:
        return ["bash", "-e", "-c", s["run"]]
    raise ValueError(f"no stand-in for shell {shell!r}")


def argv(name, s, job_id=None):
    doc = workflow(name)
    return github_shell(doc, doc["jobs"][job_id] if job_id else job(name), s)


class Shell(unittest.TestCase):
    def test_every_home_job_with_run_steps_runs_them_with_bash_and_pipefail(self):
        for path in sorted(WF.glob("home-*.yml")):
            doc = yaml.safe_load(path.read_text())
            for job_id, j in doc["jobs"].items():
                if not any("run" in s for s in j.get("steps") or []):
                    continue
                with self.subTest(workflow=path.name, job=job_id):
                    self.assertEqual((j.get("defaults") or {}).get("run", {}).get("shell"), "bash")
                    for s in j["steps"]:
                        if "run" in s:
                            self.assertEqual(s.get("shell", "bash"), "bash", s.get("name"))
                            self.assertEqual(github_shell(doc, j, s)[:5], ["bash", "--noprofile", "--norc", "-eo", "pipefail"])

    def test_every_action_step_runs_with_bash_and_pipefail_and_reads_its_inputs_through_env(self):
        files = sorted(ACTIONS.rglob("*"))
        self.assertEqual([f.relative_to(ACTIONS).as_posix() for f in files if f.is_file()], ["credentials/action.yml", "imports-hold-root-only/action.yml", "platform-pin/action.yml", "site-hosts/action.yml",
                          "tailnet-join/action.yml"])
        for use in (PIN_ACTION, CREDENTIALS_ACTION, *STEP_ACTIONS):
            doc, s = action(use)
            with self.subTest(action=use):
                self.assertEqual(doc["runs"]["using"], "composite")
                self.assertEqual(s["shell"], "bash")
                self.assertEqual(action_argv(use)[:5], ["bash", "--noprofile", "--norc", "-eo", "pipefail"])
                self.assertNotIn("${{", s["run"])
                self.assertEqual(sorted(s["env"].values()), sorted(f"${{{{ inputs.{k} }}}}" for k in doc["inputs"]))
                self.assertNotIn("secrets.", yaml.safe_dump(doc))  # a composite action has no secrets context: the job passes each
                # A job's default working directory does not reach an action's step: one that reads ../home or scripts/ names it.
                self.assertEqual(s.get("working-directory"), "platform" if use in STEP_ACTIONS else None)

    def test_no_shell_is_bash_without_pipefail(self):
        s = {"run": "false | true"}
        self.assertEqual(github_shell({}, {}, s), ["bash", "-e", "-c", "false | true"])
        self.assertEqual(subprocess.run(github_shell({}, {}, s), check=False).returncode, 0)
        self.assertEqual(subprocess.run(github_shell({}, {"defaults": {"run": {"shell": "bash"}}}, s), check=False).returncode, 1)


FINGERPRINT = "../home/scripts/root-fingerprint.sh"
COMPARE_IF = "always() && steps.before.outcome == 'success'"


def fingerprint_problems(steps, wrapped, after="compare"):
    """What is missing for the root-access fingerprint to wrap the first step whose run contains `wrapped` (a play or a
    terraform command): a `before` save ahead of it, and a compare (the upgrade: a report) after it that runs even when
    it failed."""
    runs = [s.get("run", "") for s in steps]
    at = next((i for i, r in enumerate(runs) if wrapped in r), None)
    if at is None:
        return [f"no step runs {wrapped!r}"]
    saves = [i for i, r in enumerate(runs) if f"bash -s save < {FINGERPRINT}" in r]
    compares = [i for i, r in enumerate(runs) if f"bash -s {after} < {FINGERPRINT}" in r]
    out = []
    if not any(i < at and steps[i].get("id") == "before" for i in saves):
        out.append("no step with id before saves the fingerprint ahead of it")
    if not any(i > at and steps[i].get("if") == COMPARE_IF for i in compares):
        out.append(f"no step after it {'compares' if after == 'compare' else 'reports'} the fingerprint with if: {COMPARE_IF}")
    return out


class Fingerprint(unittest.TestCase):
    """Every job that touches a Proxmox host as root is wrapped (Tasks 9-12 reuse fingerprint_problems)."""

    def test_the_proxmox_host_play_is_wrapped(self):
        self.assertEqual(fingerprint_problems(job(PROXMOX)["steps"], "ansible-playbook ../home/playbooks/proxmox-host.yml"), [])

    def test_a_missing_or_misplaced_step_is_found(self):
        steps = job(PROXMOX)["steps"]
        before = next(i for i, s in enumerate(steps) if s.get("id") == "before")
        play = next(i for i, s in enumerate(steps) if "ansible-playbook" in s.get("run", ""))
        compare = next(i for i, s in enumerate(steps) if "bash -s compare" in s.get("run", ""))
        unguarded = [dict(s, **{"if": "always()"}) if i == compare else s for i, s in enumerate(steps)]
        unnamed = [{k: v for k, v in s.items() if k != "id"} if i == before else s for i, s in enumerate(steps)]
        late = [s for i, s in enumerate(steps) if i != before]
        late.insert(play, steps[before])
        early = [s for i, s in enumerate(steps) if i != compare]
        early.insert(play, steps[compare])
        wrapped = "ansible-playbook"
        self.assertEqual(fingerprint_problems(unguarded, wrapped), [f"no step after it compares the fingerprint with if: {COMPARE_IF}"])
        self.assertEqual(fingerprint_problems(unnamed, wrapped), ["no step with id before saves the fingerprint ahead of it"])
        self.assertEqual(fingerprint_problems(late, wrapped), ["no step with id before saves the fingerprint ahead of it"])
        self.assertEqual(fingerprint_problems(early, wrapped), [f"no step after it compares the fingerprint with if: {COMPARE_IF}"])
        self.assertEqual(fingerprint_problems(steps, "terraform apply"), ["no step runs 'terraform apply'"])


class Trees(unittest.TestCase):
    def test_there_are_three_and_they_are_called_only(self):
        self.assertEqual(sorted(p.name for p in WF.glob("home-*.yml")), sorted([*HOME, PROXMOX, PLAN_WF, APPLY_WF, UPGRADE, BUMP, CHECK_WF, FACTS_WF, GUEST_WF]))
        for name in [*HOME, PROXMOX]:
            doc = workflow(name)
            with self.subTest(name=name):
                self.assertEqual(set(doc[True]), {"workflow_call"})
                self.assertNotIn("secrets", doc[True]["workflow_call"])
                inputs = doc[True]["workflow_call"]["inputs"]
                for given in ("platform_repository", "platform_ref"):
                    self.assertEqual((inputs[given]["type"], inputs[given]["required"]), ("string", True))
                self.assertNotIn("home_ref", inputs)
                self.assertEqual((inputs["instance_path"]["default"], inputs["mode"]["default"]), (".", "check"))
                self.assertEqual((inputs["checkout"]["type"], inputs["checkout"]["default"]), ("string", "sha"))
                self.assertEqual(doc["permissions"], {"contents": "read"})
                self.assertNotIn("concurrency", doc)  # the caller's

    def test_every_play_is_a_playbook_here_that_home_play_admits(self):
        for name, play in PLAYS.items():
            with self.subTest(name=name):
                self.assertEqual(play["playbook"], name)
                self.assertLessEqual(set(play), set(PLAY_INPUTS))
                self.assertTrue((ROOT / f"playbooks/{name}.yml").is_file())
        inputs = workflow(PLAY_WF)[True]["workflow_call"]["inputs"]
        for k, (kind, required, default) in PLAY_INPUTS.items():
            self.assertEqual((inputs[k]["type"], inputs[k].get("required", False), inputs[k].get("default")), (kind, required, default))
        admitted = re.findall(r'case "\$PLAY" in ([a-z|-]+)\) ;;', step(PLAY_WF, HOME_INPUTS)["run"])
        self.assertEqual(admitted, ["|".join(sorted(PLAYS))])

    def test_three_trees_and_the_platform_first_on_the_roles_path(self):
        for name in [*HOME, PROXMOX]:
            j = job(name)
            with self.subTest(name=name):
                checkouts = [j["steps"][i] for i in (0, 1, 3)]
                self.assertEqual([s["uses"] for s in checkouts], [CHECKOUT] * 3)
                self.assertEqual([s["with"] for s in checkouts], TREES)
                self.assertEqual([s.get("uses") for s in j["steps"]].count(CHECKOUT), 4 if name == PLAY_WF else 3)
                self.assertEqual(j["defaults"], {"run": {"working-directory": "platform", "shell": "bash"}})
                self.assertEqual(j["env"]["PLATFORM_INSTANCE_DIR"], "../${{ inputs.instance_path }}")
                self.assertEqual(j["env"]["ANSIBLE_ROLES_PATH"], "roles:../home/roles" + (":../code/roles" if name == PLAY_WF else ""))
                self.assertEqual(j["environment"], "proxmox-${{ inputs.site }}" if name == PROXMOX else "${{ inputs.environment }}")
                if name in HOME:  # a proxmox-<site> run queues with the site's jobs; a production run with its host's
                    host = "inputs.host || inputs.host_group" if name == PLAY_WF else "inputs.host"  # a group's play may have no host
                    self.assertEqual(j["concurrency"], {"group": "${{ inputs.environment == 'production' && format('" + HOST_GROUP +
                                                        "{0}', " + host + ") || inputs.environment }}", "cancel-in-progress": False})
                local = [s["uses"] for s in j["steps"] if str(s.get("uses", "")).startswith("./")]
                self.assertEqual(local, [PIN_ACTION, SETUP, CREDENTIALS_ACTION])
                self.assertEqual(j["steps"][2], PIN)  # platform/ does not exist yet: the action's step runs in the workspace
                for s in j["steps"]:
                    self.assertNotIn("working-directory", s)
                text = (WF / name).read_text()
                for banned in ("GITHUB_WORKSPACE", "github.workspace", "github.workflow_sha", "inputs.home_ref"):
                    self.assertNotIn(banned, text)

    def test_a_production_hosts_group_is_no_callers_workflow_level_group(self):
        """One group at a caller's workflow level and on the job it calls deadlocks the run. A caller's group is its file's
        name, with a host's after it: neither holds a `/`, so no caller's group is a host's group here."""
        self.assertIn("/", HOST_GROUP)
        for name in HOME:
            self.assertNotRegex(name.removesuffix(".yml"), r"[^a-z-]")
            self.assertEqual((WF / name).read_text().count("concurrency:"), 1)
        for name in HOME:
            with self.subTest(name=name):
                s = step(name, BACKUP_INPUTS if name == BACKUP_WF else HOME_INPUTS)
                environment, site = ("proxmox-example", "example") if name == BACKUP_WF else ("production", "")
                # The group's name comes from host, or in home-play.yml from host_group when there is none.
                cases = [(host, "", rc) for host, rc in (("db", 0), ("home-host/db", 1), ("a/b", 1), ("/", 1))]
                if name == PLAY_WF:
                    cases += [("", "database", 0), ("", "home-host/database", 1), ("", "a/b", 1), ("", "/", 1), ("db", "a/b", 1)]
                for host, group, rc in cases:
                    with tempfile.TemporaryDirectory() as d:
                        Path(d, "inst/nodes").mkdir(parents=True)
                        Path(d, "inst/nodes/example.yml").write_text("site: example\n")
                        r = subprocess.run(argv(name, s), cwd=d, capture_output=True, text=True, check=False, env=child_env(
                            {"ENVIRONMENT": environment, "SITE": site, "HOST": host, "PLATFORM_INSTANCE_DIR": str(Path(d, "inst")),
                             **play_env({"playbook": "db", "host_group": group})}))
                    self.assertEqual(r.returncode, rc, host + group + r.stdout + r.stderr)

    def test_the_play_is_the_home_trees(self):
        for name, play, address in ((PLAY_WF, '"../home/playbooks/$PLAY.yml"', "$ADDRESS"), (BACKUP_WF, "../home/playbooks/backup.yml", "ansible_host")):
            with self.subTest(name=name):
                self.assertIn(f"play={play} ", play_step(name)["run"])
                self.assertIn("play=../home/playbooks/guest-update.yml", play_step(name)["run"])
                self.assertIn('ansible-playbook "$play" ', play_step(name)["run"])
                self.assertIn(f"-e \"{address}=", play_step(name)["run"])
        # The play, its address variable and its group reach home-play.yml's scripts through the job's environment only.
        for j in workflow(PLAY_WF)["jobs"].values():
            self.assertEqual({k: j["env"][k] for k in play_env(PLAYS["db"])}, {
                "PLAY": "${{ inputs.playbook }}", "ADDRESS": "${{ inputs.address_variable }}", "GROUP": "${{ inputs.host_group }}",
                "CODE_REPOSITORY": "${{ inputs.code_repository }}", "CODE_REF": "${{ inputs.code_ref }}"})
            for s in j["steps"]:
                self.assertNotIn("${{", s.get("run", ""))
        self.assertEqual(play_step(PLAY_WF)["env"], {"MODE": "${{ inputs.mode }}", "PEER_IP": "${{ steps.ts.outputs.peer_ip }}"})
        for play in ("db", "app", "guest", "guest-update"):
            with self.subTest(play=play):
                first = yaml.safe_load((ROOT / f"playbooks/{play}.yml").read_text())[0]
                self.assertEqual(first["ansible.builtin.import_playbook"], INSTANCE_CHECK)
                self.assertTrue((ROOT / "playbooks" / INSTANCE_CHECK).is_file())
        self.assertIn("ansible-playbook ../home/playbooks/proxmox-host.yml ", play_step(PROXMOX)["run"])
        first = yaml.safe_load((ROOT / "playbooks/proxmox-host.yml").read_text())[0]
        self.assertEqual(first["ansible.builtin.import_playbook"], INSTANCE_CHECK)


class Mode(unittest.TestCase):
    def run_script(self, name, s, env, cwd):
        return subprocess.run(argv(name, s), cwd=cwd, env=child_env(env), capture_output=True, text=True, check=False)

    def test_the_mode_is_checked_before_any_secret(self):
        for name in [*HOME, PROXMOX]:
            steps = job(name)["steps"]
            titles = [s.get("name", s.get("uses")) for s in steps]
            first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
            with self.subTest(name=name):
                title, modes = (GUEST_MODE_STEP, "check, converge or update") if name in HOME else (MODE_STEP, "check or converge")
                self.assertLess(titles.index(title), first_secret)
                mode = step(name, title)
                self.assertEqual(mode["env"], {"MODE": "${{ inputs.mode }}"})
                self.assertNotIn("if", mode)
                with tempfile.TemporaryDirectory() as d:
                    for given, rc in (("check", 0), ("converge", 0), ("update", 0 if name in HOME else 1), ("", 1), ("Check", 1),
                                      ("plan", 1), ("check\nconverge", 1)):
                        r = self.run_script(name, mode, {"MODE": given}, d)
                        self.assertEqual(r.returncode, rc, given)
                        self.assertEqual(r.stdout, "" if rc == 0 else f"::error::mode is not {modes}; nothing ran.\n", given)

    def test_check_runs_the_play_with_check_and_converge_without(self):
        """A stand-in ansible-playbook records its arguments; --diff never: it would print the rendered secrets."""
        for label, name, play, address, own in guest_runs():
            s = play_step(name)
            for mode, flagged in (("check", True), ("converge", False)):
                with self.subTest(name=label, mode=mode), tempfile.TemporaryDirectory() as d:
                    bin_dir = Path(d, "bin")
                    bin_dir.mkdir()
                    fake = bin_dir / "ansible-playbook"
                    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                    fake.chmod(0o755)
                    env = {**{k: "100.64.0.9" for k in ("PEER_IP", "GUEST_IP")}, "MODE": mode, "HOST": "vm-1",
                           "ENVIRONMENT": "production", **own,
                           "ARGS_FILE": str(Path(d, "args")), "PATH": f"{bin_dir}:{caller_path()}"}
                    r = self.run_script(name, s, env, d)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    args = Path(d, "args").read_text().splitlines()
                    self.assertEqual(args[0], f"../home/playbooks/{play}.yml")
                    self.assertEqual("--check" in args, flagged)
                    self.assertNotIn("--diff", args)
                    self.assertIn(f"{address}=100.64.0.9", args)
                    self.assertIn(PLATFORM_VARS, " ".join(args))
                    self.assertEqual(args[args.index("--limit") + 1], "vm-1")

    def test_only_reviewed_read_only_probes_run_in_check_mode(self):
        """Check mode changes nothing while the only tasks that run for real are the reviewed probes, word for word."""
        files = [ROOT / f for f in HOME_FILES] + [p for r in HOME_ROLES for p in sorted((ROOT / "roles" / r).rglob("*.y*ml"))]
        found = {}
        for f in files:
            rel = str(f.relative_to(ROOT))
            doc = yaml.safe_load(f.read_text()) or []
            if rel.startswith("playbooks/"):
                tasks = [t for play in doc for k in TASK_LISTS for t in play.get(k) or []]
            else:  # defaults, vars and meta hold no task, so no check_mode either
                tasks = doc if f.parent.name in ("tasks", "handlers") else []
            reals = [t for t in walk(tasks) if "check_mode" in t]
            with self.subTest(file=rel):
                # One mention per probe: none on a play, block, role entry or keyword.
                self.assertEqual(len(re.findall(r"\bcheck_mode\b", f.read_text())), len(reals))
            for t in reals:
                key = (rel, t.get("name"))
                with self.subTest(task=key):
                    self.assertIn(key, PROBES)
                    self.assertNotIn(key, found, "duplicate task name")
                    self.assertIs(t["check_mode"], False)
                    self.assertIs(t.get("changed_when"), False)
                    self.assertNotIn("notify", t)
                    self.assertEqual(set(t) & MODULE_KEYS, {"ansible.builtin.command"})
                    self.assertEqual((t["ansible.builtin.command"], (t.get("args") or {}).get("stdin")), PROBES[key])
                found[key] = t
        self.assertEqual(set(found), set(PROBES))


UPGRADE_INPUTS = "The site has a site file, and kernel is empty or the typed upgrade kernel"
FAKE_SSH = """#!/bin/sh
n=$(($(cat "$D/n" 2>/dev/null || echo 0) + 1)); echo "$n" > "$D/n"
printf '%s\\n' "$*" >> "$D/ssh.args"
cat > "$D/stdin.$n"
printf '%s\\n' "$SSH_SAYS"
eval "rc=\\${SSH_RC_$n:-\\${SSH_RC:-0}}"
exit "$rc"
"""


class Upgrade(unittest.TestCase):
    """proxmox-upgrade (spec 5.4): the owner's act, approved in the node's environment; a root-access difference is
    reported in the summary, never latched, and does not fail the run."""

    def setUp(self):
        self.doc, self.job, self.steps = workflow(UPGRADE), job(UPGRADE), job(UPGRADE)["steps"]

    def run_step(self, title, env, hosts="pve-a pve-b", name=UPGRADE):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for sub in ("bin", "platform", "home", "tmp"):
            (d / sub).mkdir()
        (d / "home/scripts").symlink_to(ROOT / "scripts")
        (d / "bin/ssh").write_text(FAKE_SSH)
        (d / "bin/ssh").chmod(0o755)
        (d / "tmp/addresses.json").write_text('{"proxmox_host_addresses": {"pve-a": "100.64.0.1", "pve-b": "100.64.0.2", '
                                              '"pve-c": "100.64.0.3"}}')
        (d / "summary").write_text("")
        s = step(name, title)
        r = subprocess.run(argv(name, s), cwd=d / "platform",
                           env=child_env({"PATH": f"{d / 'bin'}:{caller_path()}", "D": str(d), "HOSTS": hosts,
                                          "RUNNER_TEMP": str(d / "tmp"), "GITHUB_STEP_SUMMARY": str(d / "summary"),
                                          "PLATFORM_INSTANCE_DIR": "../inst", **env}),
                           capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
        calls = (d / "ssh.args").read_text().splitlines() if (d / "ssh.args").exists() else []
        self.assertEqual((d / "summary").read_text(), "", "only the Summary step, after the log guard, writes the run's summary")
        return r, calls, d

    def test_it_is_called_with_site_kernel_and_the_platform_pin(self):
        self.assertEqual(set(self.doc[True]), {"workflow_call"})
        call = self.doc[True]["workflow_call"]
        self.assertEqual(set(call), {"inputs"})
        self.assertEqual({k: (v["type"], v.get("required", False), v.get("default")) for k, v in call["inputs"].items()},
                         {"instance_path": ("string", False, "."), "site": ("string", True, None),
                          "platform_repository": ("string", True, None), "platform_ref": ("string", True, None),
                          "confirm": ("string", True, None), "kernel": ("string", False, ""),
                          "checkout": ("string", False, "sha"), "allowed_refs": ("string", False, "refs/heads/main")})
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertNotIn("concurrency", self.doc)

    def test_the_node_environment_and_concurrency_three_trees(self):
        j = self.job
        self.assertEqual(j["environment"], "proxmox-${{ inputs.site }}")
        self.assertEqual(j["concurrency"], {"group": "proxmox-${{ inputs.site }}", "cancel-in-progress": False})
        self.assertEqual(j["defaults"], {"run": {"working-directory": "platform", "shell": "bash"}})
        self.assertEqual(j["env"]["PLATFORM_INSTANCE_DIR"], "../${{ inputs.instance_path }}")
        checkouts = [self.steps[i] for i in (0, 1, 3)]
        self.assertEqual([s["uses"] for s in checkouts], [CHECKOUT] * 3)
        self.assertEqual([s["with"] for s in checkouts], TREES)
        self.assertEqual([s.get("uses") for s in self.steps].count(CHECKOUT), 3)
        self.assertEqual(self.steps[2], PIN)
        self.assertEqual([s["uses"] for s in self.steps if str(s.get("uses", "")).startswith("./")], [PIN_ACTION, SETUP, CREDENTIALS_ACTION])

    def test_only_the_nodes_keys_and_inputs_through_env(self):
        text = (WF / UPGRADE).read_text()
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", text)), {"NODE_SSH_KEY", "SOPS_AGE_SSH_PRIVATE_KEY"})
        for s in self.steps:
            self.assertNotIn("${{", s.get("run", ""))
        self.assertIn('scripts/runner-tailnet.sh up key "secrets/nodes/$SITE/ci-authkey.sops.yaml" tailscale_authkey', text)
        self.assertEqual(self.steps[-1], {"name": "Leave tailnet", "if": "always()", "run": "scripts/runner-tailnet.sh down"})

    def test_the_inputs_are_checked_before_any_secret(self):
        titles = [s.get("name", s.get("uses")) for s in self.steps]
        first_secret = next(i for i, s in enumerate(self.steps) if "secrets." in yaml.safe_dump(s))
        self.assertLess(titles.index(UPGRADE_INPUTS), first_secret)
        s = step(UPGRADE, UPGRADE_INPUTS)
        self.assertEqual(s["env"], {"SITE": "${{ inputs.site }}", "KERNEL": "${{ inputs.kernel }}"})
        for site, kernel, rc in (("example", "", 0), ("example", "upgrade kernel", 0), ("example", "Upgrade kernel", 1),
                                 ("example", "yes", 1), ("example", "upgrade kernel\n", 1), ("Example", "", 1),
                                 ("../x", "", 1), ("missing", "", 1)):
            with self.subTest(site=site, kernel=kernel), tempfile.TemporaryDirectory() as d:
                (Path(d) / "inst/nodes").mkdir(parents=True)
                (Path(d) / "inst/nodes/example.yml").write_text("site: example\n")
                (Path(d) / "platform").mkdir()
                r = subprocess.run(argv(UPGRADE, s), cwd=Path(d) / "platform",
                                   env=child_env({"SITE": site, "KERNEL": kernel, "PLATFORM_INSTANCE_DIR": "../inst"}),
                                   capture_output=True, text=True, check=False)
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertEqual("nothing ran" in r.stdout, rc != 0)

    def test_the_fingerprint_wraps_the_upgrade_and_reports_never_latching(self):
        self.assertEqual(fingerprint_problems(self.steps, "../home/scripts/host-upgrade.sh", after="report"), [])
        self.assertNotIn("bash -s compare", (WF / UPGRADE).read_text())
        self.assertEqual(fingerprint_problems(self.steps, "../home/scripts/host-upgrade.sh"),
                         [f"no step after it compares the fingerprint with if: {COMPARE_IF}"])

    def test_the_kernel_input_reaches_a_host_only_as_the_kernel_flag(self):
        title = next(s["name"] for s in self.steps if "host-upgrade.sh" in s.get("run", ""))
        self.assertEqual(step(UPGRADE, title)["env"]["KERNEL"], "${{ inputs.kernel }}")
        for kernel, tail in (("", "sudo bash -s --"), ("upgrade kernel", "sudo bash -s -- --kernel")):
            with self.subTest(kernel=kernel):
                r, calls, d = self.run_step(title, {"KERNEL": kernel, "SSH_SAYS": "pve-manager 9.0.10 -> 9.1.2"})
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(len(calls), 2)
                self.assertTrue(calls[0].endswith(f"homelab@100.64.0.1 {tail}") and calls[1].endswith(f"homelab@100.64.0.2 {tail}"), calls)
                self.assertIn("StrictHostKeyChecking=yes", calls[0])
                self.assertEqual((d / "stdin.1").read_text(), (ROOT / "scripts/host-upgrade.sh").read_text())
                for held in ("summary.md", "job.log"):  # what a host printed waits for the log guard
                    self.assertIn("pve-manager 9.0.10 -> 9.1.2", (d / "tmp" / held).read_text())
                self.assertEqual(r.stdout + r.stderr, "")

    def test_a_refused_host_stops_the_run_before_the_next(self):
        title = next(s["name"] for s in self.steps if "host-upgrade.sh" in s.get("run", ""))
        r, calls, d = self.run_step(title, {"KERNEL": "", "SSH_RC": "1", "SSH_SAYS": "refused: a kernel change"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("refused: a kernel change", (d / "tmp/summary.md").read_text())
        self.assertNotIn("refused: a kernel change", r.stdout + r.stderr)

    def test_a_failed_host_stops_the_run_at_that_host(self):
        title = next(s["name"] for s in self.steps if "host-upgrade.sh" in s.get("run", ""))
        r, calls, d = self.run_step(title, {"KERNEL": "", "SSH_RC_2": "100", "SSH_SAYS": "apt-get failed"}, hosts="pve-a pve-b pve-c")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([re.search(r"homelab@\S+", c).group() for c in calls], ["homelab@100.64.0.1", "homelab@100.64.0.2"])
        self.assertIn("::error::pve-b: the upgrade was refused or failed", r.stdout)
        self.assertNotIn("pve-c", (d / "tmp/summary.md").read_text())

    def test_a_root_access_difference_is_reported_and_the_run_passes(self):
        s = next(s for s in self.steps if f"bash -s report < {FINGERPRINT}" in s.get("run", ""))
        said = "root access changed (reported, not latched):\n  sshd.permitrootlogin"
        r, calls, d = self.run_step(s["name"], {"SSH_SAYS": said})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(calls), 2)
        self.assertIn("::warning::", r.stdout)
        for held in ("summary.md", "job.log"):
            self.assertIn("sshd.permitrootlogin", (d / "tmp" / held).read_text())
        self.assertNotIn("sshd.permitrootlogin", r.stdout + r.stderr)
        self.assertEqual((d / "stdin.1").read_text(), (ROOT / "scripts/root-fingerprint.sh").read_text())
        r, _, _ = self.run_step(s["name"], {"SSH_SAYS": "root access unchanged"})
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("::warning::", r.stdout)
        r, _, _ = self.run_step(s["name"], {"SSH_SAYS": "no saved fingerprint", "SSH_RC": "2"})
        self.assertEqual(r.returncode, 1)


class Confirm(unittest.TestCase):
    """A converge and a host upgrade run only with the site's name typed (spec 5.4): GitHub does not enforce the node
    environment's approval on a private repository, so the typed name stands in for it."""

    def test_converge_and_upgrade_need_confirm(self):
        typed = "::error::confirm is not the site's name; nothing ran.\n"
        cases = {PROXMOX: ("run", [("check", "example", "", 0), ("check", "example", "other", 0), ("converge", "example", "example", 0),
                                   ("converge", "example", "", 1), ("converge", "example", "Example", 1),
                                   ("converge", "example", "example\nx", 1), ("converge", "", "", 1), ("update", "example", "", 1),
                                   ("", "example", "", 1)]),
                 UPGRADE: ("upgrade", [("", "example", "example", 0), ("", "example", "", 1), ("", "example", "pve", 1), ("", "", "", 1)])}
        for name, (main, runs_) in cases.items():
            doc = workflow(name)
            with self.subTest(name=name):
                self.assertEqual(list(doc["jobs"]), ["confirm", main])
                self.assertEqual(doc["jobs"][main]["needs"], "confirm")
                self.assertNotIn("if", doc["jobs"][main], "a failed confirm job must skip it")
                confirm = doc["jobs"]["confirm"]
                text = yaml.safe_dump(confirm)
                for word in ("environment", "secrets.", "uses", "concurrency"):
                    self.assertNotIn(word, text, "the confirm job names no environment, reads no secret and checks nothing out")
                given = doc[True]["workflow_call"]["inputs"]["confirm"]
                self.assertEqual((given["type"], given.get("required", False), given.get("default")),
                                 ("string", False, "") if name == PROXMOX else ("string", True, None))
                ref, s = confirm["steps"]
                self.assertEqual(ref["name"], REF_STEP)
                self.assertNotIn("${{", s["run"])
                for mode, site, confirm_, rc in runs_:
                    with self.subTest(mode=mode, site=site, confirm=confirm_):
                        r = subprocess.run(argv(name, s, "confirm"), env=child_env({"MODE": mode, "SITE": site, "CONFIRM": confirm_}),
                                           capture_output=True, text=True, check=False)
                        self.assertEqual((r.returncode, r.stdout), (rc, typed if rc else ""), r.stderr)


class PlatformPin(unittest.TestCase):
    """One copy of the check, the platform-pin action: every job that checks the platform out uses it just before."""

    def test_only_a_repository_and_a_full_sha_reach_the_checkout(self):
        sha = "a" * 40
        doc, s = action(PIN_ACTION)
        self.assertEqual(s["env"], {"REPO": "${{ inputs.repository }}", "REF": "${{ inputs.ref }}"})
        self.assertEqual({k: v["required"] for k, v in doc["inputs"].items()}, {"repository": True, "ref": True})
        cases = (("o/platform", sha, 0), ("o/platform", "c" * 64, 0), ("o/platform", "main", 1), ("o/platform", "v1.2.3", 1),
                 ("o/platform", sha[:7], 1), ("o/platform", sha.upper(), 1), ("o/platform", f"{sha}\nmain", 1),
                 ("platform", sha, 1), ("o/p/q", sha, 1), ("", sha, 1), ("o/platform", "", 1))
        for repo, ref, rc in cases:
            with self.subTest(repo=repo, ref=ref), tempfile.TemporaryDirectory() as d:
                r = subprocess.run(action_argv(PIN_ACTION), cwd=d,
                                   env=child_env({"REPO": repo, "REF": ref}), capture_output=True, text=True, check=False)
                self.assertEqual(r.returncode, rc, r.stdout)

    def test_every_job_that_checks_the_platform_out_uses_the_action_between_the_home_checkout_and_the_platforms(self):
        found = []
        for f in sorted(WF.glob("home-*.yml")):
            self.assertNotIn("platform_repository is not", f.read_text(), "a copy of the action's check")
            for name, j in workflow(f.name)["jobs"].items():
                steps = j.get("steps", [])
                at = [i for i, s in enumerate(steps) if s.get("uses") == CHECKOUT and s["with"].get("repository") == "${{ inputs.platform_repository }}"]
                if not at:
                    self.assertNotIn(PIN_ACTION, [s.get("uses") for s in steps])
                    continue
                found.append((f.name, name))
                with self.subTest(workflow=f.name, job=name):
                    self.assertEqual(at, [3])
                    self.assertEqual((steps[1]["uses"], steps[1]["with"]), (CHECKOUT, TREES[1]))
                    self.assertEqual(steps[2], PIN)
                    self.assertEqual(steps[3]["with"]["ref"], "${{ inputs.platform_ref }}")
        self.assertEqual(found, [(BACKUP_WF, "run"), (BUMP, "bump"), (CHECK_WF, "check"), (FACTS_WF, "facts"), (PLAY_WF, "run"),
                                 (APPLY_WF, "retire"), (APPLY_WF, "plan"), (APPLY_WF, "apply"), (PROXMOX, "run"), (PLAN_WF, "plan"),
                                 (UPGRADE, "upgrade")])


class Credentials(unittest.TestCase):
    """One copy of the step that writes the keys, the credentials action: each job passes it its two secrets."""

    def test_the_keys_go_to_files_only_the_user_reads_and_nothing_is_printed(self):
        doc, s = action(CREDENTIALS_ACTION)
        self.assertEqual(s["env"], {"SSH_KEY": "${{ inputs.ssh_key }}", "SOPS_KEY": "${{ inputs.sops_key }}"})
        self.assertEqual({k: v["required"] for k, v in doc["inputs"].items()}, {"ssh_key": True, "sops_key": True})
        ssh, sops = "fake-ssh-key-line-1\nfake-ssh-key-line-2", "fake-sops-key"
        with tempfile.TemporaryDirectory() as d:
            for sub in ("home", "tmp", "work"):
                Path(d, sub).mkdir()
            Path(d, "env").write_text("")
            r = subprocess.run(action_argv(CREDENTIALS_ACTION), cwd=Path(d, "work"), capture_output=True, text=True, check=False, env=child_env(
                {"HOME": str(Path(d, "home")), "RUNNER_TEMP": str(Path(d, "tmp")), "GITHUB_ENV": str(Path(d, "env")), "SSH_KEY": ssh, "SOPS_KEY": sops}))
            self.assertEqual((r.returncode, r.stdout + r.stderr), (0, ""))
            key, sops_key = Path(d, "home/.ssh/id_ed25519"), Path(d, "tmp/sops_key")
            self.assertEqual((key.read_text(), sops_key.read_text()), (ssh + "\n", sops + "\n"))
            self.assertEqual([oct(f.stat().st_mode & 0o777) for f in (key.parent, key, sops_key)], ["0o700", "0o600", "0o600"])
            self.assertEqual(Path(d, "env").read_text(), f"SOPS_AGE_SSH_PRIVATE_KEY_FILE={sops_key}\n")
            self.assertEqual(list(Path(d, "work").iterdir()), [])

    def test_every_step_that_reads_a_key_is_the_action_with_the_jobs_own_two(self):
        """A guest's job passes production's deploy key or the node's, never both; a node's job the node's."""
        found = []
        for f in sorted(WF.glob("home-*.yml")):
            self.assertNotIn("id_ed25519", f.read_text(), "a copy of the action's step")
            for name, j in workflow(f.name)["jobs"].items():
                for s in j.get("steps", []):
                    if not re.search(r"secrets\.\w*(SSH|SOPS)\w*", yaml.safe_dump(s)):
                        continue
                    found.append((f.name, name))
                    with self.subTest(workflow=f.name, job=name):
                        guest = f.name in HOME
                        title = CREDENTIALS_STEP + ("; production's deploy key or the node's key, never both" if guest else "")
                        self.assertEqual(s, {"name": title, "uses": CREDENTIALS_ACTION, "with": GUEST_KEYS if guest else NODE_KEYS})
        self.assertEqual(found, [(BACKUP_WF, "run"), (PLAY_WF, "run"), (APPLY_WF, "retire"), (APPLY_WF, "plan"), (APPLY_WF, "apply"),
                                 (PROXMOX, "run"), (PLAN_WF, "plan"), (UPGRADE, "upgrade")])


SITE_STEP = "The inputs: a plain site with a site file"  # apply's adds: a guest's name as target, first contact only with one
GUARD_IF = "always() && steps.guard.outcome == 'success'"
GUARD_TRAP = "trap 'rm -f \"$RUNNER_TEMP/guard.json\" \"$RUNNER_TEMP/join.json\"' EXIT"
JOB_LOG = '>> "$RUNNER_TEMP/job.log" 2>&1'
TF_RUN = "../home/scripts/tf-run.sh"
SITES_CHECK = 'python3 ../home/scripts/compat-check.py --sites "$PLATFORM_INSTANCE_DIR"'
PLAIN_GUEST = '[[ "$g" =~ ^[a-z0-9][a-z0-9-]*$ ]]'


def terraform_jobs():
    """(workflow, job id, steps) of every job that runs Terraform on a node."""
    return [(name, j, workflow(name)["jobs"][j]["steps"]) for name in (PLAN_WF, APPLY_WF) for j in workflow(name)["jobs"]
            if j not in FIRST_JOBS]


def runs(steps, needle):
    return [i for i, s in enumerate(steps) if needle in s.get("run", "")]


class PlanApply(unittest.TestCase):
    """home-proxmox-plan.yml and home-proxmox-apply.yml (spec 5.3, 5.5): retire, plan, apply on the node, as homelab."""

    def test_inputs_and_outputs(self):
        common = {"instance_path": ("string", "."), "site": ("string", None), "platform_repository": ("string", None),
                  "platform_ref": ("string", None), "checkout": ("string", "sha"), "allowed_refs": ("string", "refs/heads/main")}
        extra = {APPLY_WF: {"target_guest": ("string", ""), "first_contact": ("boolean", False), "plan_sha256": ("string", "")}, PLAN_WF: {}}
        for name in (PLAN_WF, APPLY_WF):
            doc = workflow(name)
            with self.subTest(name=name):
                self.assertEqual(set(doc[True]), {"workflow_call"})
                call = doc[True]["workflow_call"]
                self.assertNotIn("secrets", call)
                self.assertEqual({k: (v["type"], v.get("default")) for k, v in call["inputs"].items()}, {**common, **extra[name]})
                for k in ("site", "platform_repository", "platform_ref"):
                    self.assertIs(call["inputs"][k]["required"], True)
                self.assertEqual(doc["permissions"], {"contents": "read"})
                self.assertNotIn("concurrency", doc)
        self.assertEqual(workflow(APPLY_WF)[True]["workflow_call"]["outputs"]["host_key"]["value"], "${{ jobs.apply.outputs.host_key }}")
        self.assertNotIn("outputs", workflow(PLAN_WF)[True]["workflow_call"])

    def test_apply_without_a_hash_never_applies(self):
        """A run without plan_sha256 retires and plans; its plan job admits the plan it gated and names the hash to type."""
        jobs = workflow(APPLY_WF)["jobs"]
        self.assertEqual(list(jobs), ["ref", "retire", "plan", "apply"])
        self.assertEqual(list(workflow(PLAN_WF)["jobs"]), ["inputs", "plan"])
        self.assertEqual(jobs["apply"]["if"], "inputs.plan_sha256 != ''")
        for j in ("retire", "plan"):
            for needle in (f'{TF_RUN} "$SITE" apply', "first-contact.sh", "summary.py down"):
                self.assertEqual(runs(jobs[j]["steps"], needle), [], f"{j} runs {needle}")
        steps = jobs["plan"]["steps"]
        (admit,) = runs(steps, f'{TF_RUN} "$SITE" admit "$PLAN" "$COMMIT"')
        self.assertGreater(admit, max(runs(steps, "../home/scripts/summary.py gate") + runs(steps, "--check")))
        self.assertNotIn("if", steps[admit], "a failed gate must skip it")
        self.assertEqual({k: steps[admit]["env"][k] for k in ("PLAN", "COMMIT")},
                         {"PLAN": "${{ steps.plan.outputs.sha256 }}", "COMMIT": "${{ steps.commit.outputs.sha }}"})
        self.assertIn('> "$RUNNER_TEMP/admitted.sha256"', steps[admit]["run"])
        (summary,) = runs(steps, "summary.py render")
        self.assertIn('--admitted "$RUNNER_TEMP/admitted.sha256"', steps[summary]["run"])
        self.assertNotIn("--admitted", (WF / PLAN_WF).read_text(), "the preview's plan is never saved")

    def test_apply_with_a_hash_skips_retire_and_plan(self):
        jobs = workflow(APPLY_WF)["jobs"]
        self.assertEqual(jobs["retire"]["if"], "inputs.target_guest == '' && inputs.plan_sha256 == ''")
        self.assertEqual(jobs["retire"]["needs"], "ref")
        self.assertEqual(jobs["plan"]["needs"], ["ref", "retire"])  # !cancelled() would run it after a refused ref
        self.assertEqual(jobs["plan"]["if"], "${{ !cancelled() && needs.ref.result == 'success' && inputs.plan_sha256 == '' && "
                                             "(needs.retire.result == 'success' || needs.retire.result == 'skipped') }}")
        self.assertEqual(jobs["apply"]["needs"], "ref")
        self.assertNotIn("needs.", yaml.safe_dump(jobs["apply"]), "the apply run reads nothing of a plan job")
        self.assertNotIn("outputs", jobs["plan"])
        steps = jobs["apply"]["steps"]
        s = next(x for x in steps if x.get("name", "").startswith(SITE_STEP))
        self.assertEqual(s["env"]["PLAN"], "${{ inputs.plan_sha256 }}")
        self.assertLess(steps.index(s), next(i for i, x in enumerate(steps) if "secrets." in yaml.safe_dump(x)))
        for typed, rc in (("ab" * 32, 0), ("AB" * 32, 1), ("ab" * 31, 1), ("ab" * 32 + "\nx", 1), ("latest", 1)):
            with self.subTest(typed=typed), tempfile.TemporaryDirectory() as d:
                Path(d, "inst/nodes").mkdir(parents=True)
                Path(d, "inst/nodes/example.yml").write_text("site: example\n")
                r = subprocess.run(argv(APPLY_WF, s, "apply"), cwd=d, capture_output=True, text=True, check=False, env=child_env(
                    {"SITE": "example", "TARGET": "", "FIRST_CONTACT": "false", "PLAN": typed, "PLATFORM_INSTANCE_DIR": str(Path(d, "inst"))}))
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertEqual("plan_sha256 is not a plan's SHA-256; nothing ran." in r.stdout, rc != 0)

    def test_plan_refuses_a_state_that_is_not_the_one_this_runs_retire_left(self):
        """retire and plan are two jobs in the site's queue, so another run can take it between them: retire's output is
        the checksum of the state it left, and the plan after it passes that to tf-run.sh, which refuses any other state."""
        jobs = workflow(APPLY_WF)["jobs"]
        self.assertEqual(jobs["retire"]["outputs"], {"state": "${{ steps.retire.outputs.state }}"})
        (retire,) = [s for s in jobs["retire"]["steps"] if s.get("id") == "retire"]
        self.assertEqual(retire["run"].splitlines(), [f'bash {TF_RUN} "$SITE" retire < /dev/null {JOB_LOG}',
                                                      'echo "state=$(cat "$TF_RUN_OUT/state.sha256")" >> "$GITHUB_OUTPUT"'])
        plan_ = next(s for s in jobs["plan"]["steps"] if s.get("id") == "plan")
        self.assertEqual({k: plan_["env"][k] for k in ("RETIRE", "SINCE")},
                         {"RETIRE": "${{ needs.retire.result }}", "SINCE": "${{ needs.retire.outputs.state }}"})
        self.assertNotIn("--since", (WF / PLAN_WF).read_text(), "the preview follows no retire")
        left = "ab" * 32
        for retired, since, target, rc, args in (("success", left, "", 0, f"example plan --since {left}"), ("skipped", "", "db", 0, "example plan --target db"),
                                                 ("success", "", "", 2, None), ("success", "none", "", 0, "example plan --since none")):
            with self.subTest(retire=retired, since=since), tempfile.TemporaryDirectory() as d:
                for sub in ("platform", "home/scripts", "tmp/tf-plan", "inst/nodes"):
                    Path(d, sub).mkdir(parents=True)
                shutil.copy(EXAMPLE_SITE, Path(d, "inst/nodes/example.yml"))
                shutil.copy(ROOT / "scripts/tf-run.sh", Path(d, "home/scripts/tf-run.sh"))
                Path(d, "home/terraform").symlink_to(ROOT / "terraform")
                Path(d, "ssh").write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$D/ssh.args"\ncat > /dev/null\n')
                Path(d, "ssh").chmod(0o755)
                Path(d, "tmp/addresses.json").write_text('{"pve": "100.64.0.1"}')
                r = subprocess.run(argv(APPLY_WF, plan_, "plan"), cwd=Path(d, "platform"), capture_output=True, text=True, check=False,
                                   env=child_env({"PATH": f"{d}:{caller_path()}", "D": d, "SITE": "example", "TARGET": target, "RETIRE": retired,
                                                  "SINCE": since, "RUNNER_TEMP": str(Path(d, "tmp")), "PLATFORM_INSTANCE_DIR": "../inst",
                                                  "TF_RUN_ADDRESSES": str(Path(d, "tmp/addresses.json")), "TF_RUN_OUT": str(Path(d, "tmp/tf-plan")),
                                                  "GITHUB_OUTPUT": str(Path(d, "tmp/output"))}))
                # The fake ssh returns nothing, so tf-run.sh ends with "no result" (1) once it has sent the command.
                self.assertEqual(r.returncode, 1 if args else rc, r.stdout + r.stderr + Path(d, "tmp/job.log").read_text())
                sent = Path(d, "ssh.args").read_text().strip() if Path(d, "ssh.args").exists() else None
                self.assertEqual(sent and sent.split(" tf-run ")[1].replace("proxmox_virtual_environment_container guest", "").strip(), args)

    def test_each_job_in_the_nodes_environment_and_queue_with_three_trees(self):
        for name, j, steps in terraform_jobs():
            job_ = workflow(name)["jobs"][j]
            with self.subTest(name=name, job=j):
                self.assertEqual(job_["environment"], "proxmox-${{ inputs.site }}")
                self.assertEqual(job_["concurrency"], {"group": "proxmox-${{ inputs.site }}", "cancel-in-progress": False})
                self.assertEqual(job_["defaults"], {"run": {"working-directory": "platform", "shell": "bash"}})
                self.assertEqual(job_["env"], {"PLATFORM_INSTANCE_DIR": "../${{ inputs.instance_path }}"})
                self.assertEqual([steps[i]["uses"] for i in (0, 1, 3)], [CHECKOUT] * 3)
                self.assertEqual([steps[i]["with"] for i in (0, 1, 3)], TREES)
                self.assertEqual([s.get("uses") for s in steps].count(CHECKOUT), 3)
                self.assertEqual(steps[2], PIN)
                shared = [SITE_HOSTS_ACTION, TAILNET_ACTION] + [IMPORTS_ACTION] * (j == "plan")
                self.assertEqual([s["uses"] for s in steps if str(s.get("uses", "")).startswith("./")], [PIN_ACTION, SETUP, CREDENTIALS_ACTION, *shared])
                for s in steps:
                    if s.get("uses") in STEP_ACTIONS:
                        self.assertEqual(s["with"], STEP_ACTIONS[s["uses"]])
                        self.assertEqual(s.get("id"), "site" if s["uses"] == SITE_HOSTS_ACTION else None)
                        self.assertEqual(set(s), {"name", "uses", "with", "run"} | ({"id"} if "id" in s else set()))
                text = yaml.safe_dump(steps)
                self.assertNotIn("DEPLOY_SSH_KEY", text)
                self.assertNotIn("GITHUB_TOKEN", text)
                secrets = sorted(set(re.findall(r"secrets\.(\w+)", text)))
                self.assertEqual(secrets, ["NODE_SSH_KEY", "SOPS_AGE_SSH_PRIVATE_KEY"])
                inputs_at = next(i for i, s in enumerate(steps) if s.get("name", "").startswith(SITE_STEP))
                first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
                self.assertLess(inputs_at, first_secret)
                setup = next(i for i, s in enumerate(steps) if s.get("uses") == "./platform/.github/actions/setup")
                valid = runs(steps, SITES_CHECK)
                self.assertEqual(len(valid), 1)
                self.assertTrue(setup < valid[0] < first_secret)

    def test_the_inputs_are_checked_before_any_secret(self):
        for name, j, steps in terraform_jobs():
            s = next(x for x in steps if x.get("name", "").startswith(SITE_STEP))
            cases = (("example", "", "false", 0), ("example", "db", "true", 0), ("example", "new-1", "false", 0),
                     ("Example", "", "false", 1), ("ex ample", "", "false", 1), ("", "", "false", 1), ("nosite", "", "false", 1),
                     ("example", "db;x", "false", 1), ("example", "-db", "false", 1), ("example", "", "true", 1))
            for site, target, first, rc in cases:
                with self.subTest(name=name, job=j, site=site, target=target, first=first), tempfile.TemporaryDirectory() as d:
                    Path(d, "inst/nodes").mkdir(parents=True)
                    Path(d, "inst/nodes/example.yml").write_text("site: example\n")
                    env = {"SITE": site, "TARGET": target, "FIRST_CONTACT": first, "PLAN": "ab" * 32,
                           "PLATFORM_INSTANCE_DIR": str(Path(d, "inst"))}
                    env = {k: v for k, v in env.items() if k in (s.get("env") or {}) or k == "PLATFORM_INSTANCE_DIR"}
                    r = subprocess.run(argv(name, s, j), cwd=d,
                                       env=child_env(env), capture_output=True, text=True, check=False)
                    if "TARGET" not in env and (target or first == "true"):
                        continue  # home-proxmox-plan.yml takes no target
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)

    def test_retire_and_apply_are_wrapped_by_the_fingerprint(self):
        jobs = workflow(APPLY_WF)["jobs"]
        self.assertEqual(fingerprint_problems(jobs["retire"]["steps"], f'{TF_RUN} "$SITE" retire'), [])
        self.assertEqual(fingerprint_problems(jobs["apply"]["steps"], f'{TF_RUN} "$SITE" apply'), [])
        steps = jobs["apply"]["steps"]
        compare = runs(steps, "bash -s compare < ")[0]
        for needle in ("root-only.sh /var/lib/homelab/root-only/site.json", "pct pending", "guest-host-key.sh", "first-contact.sh"):
            self.assertTrue(runs(steps, needle) and max(runs(steps, needle)) < compare, needle)
        for name, j, steps in terraform_jobs():
            if (name, j) in ((APPLY_WF, "retire"), (APPLY_WF, "apply")):
                continue
            with self.subTest(name=name, job=j):
                self.assertEqual(runs(steps, "terraform apply") + runs(steps, f'"$SITE" apply') + runs(steps, f'"$SITE" retire'), [])

    def test_the_log_guard_runs_before_the_summary_in_every_job(self):
        for name, j, steps in terraform_jobs():
            with self.subTest(name=name, job=j):
                guard = [i for i, s in enumerate(steps) if s.get("id") == "guard"]
                self.assertEqual(len(guard), 1)
                g = steps[guard[0]]
                self.assertEqual(g["if"], "always()")
                self.assertIn('../home/scripts/log-guard.sh "$RUNNER_TEMP/job.log" "$RUNNER_TEMP/guard.json"', g["run"])
                self.assertEqual(g["run"].splitlines()[0], GUARD_TRAP)  # the decrypted values go once the guard has read them
                summaries = runs(steps, "../home/scripts/summary.py render")
                self.assertEqual(len(summaries), 1)
                self.assertGreater(summaries[0], guard[0])
                self.assertEqual(steps[summaries[0]]["if"], GUARD_IF)
                self.assertIn('>> "$GITHUB_STEP_SUMMARY"', steps[summaries[0]]["run"])
                for i, s in enumerate(steps):
                    if i != summaries[0]:
                        self.assertNotIn("GITHUB_STEP_SUMMARY", s.get("run", ""))
                for needle in (TF_RUN, "root-only.sh", "pct pending", "guest-host-key.sh", "first-contact.sh", "summary.py gate"):
                    for i in runs(steps, needle):
                        self.assertLess(i, guard[0], needle)
                        for line in steps[i]["run"].splitlines():
                            if needle in line and "<<" not in line:
                                self.assertIn(JOB_LOG, steps[i]["run"], needle)
                self.assertEqual(steps[-1]["if"], "always()")
                self.assertIn("runner-tailnet.sh down", steps[-1]["run"])

    def test_root_only_ships_the_schema_and_compat_check_and_names_reach_a_host_only_plain(self):
        for name, j, steps in terraform_jobs():
            with self.subTest(name=name, job=j):
                for i in runs(steps, "root-only.sh /var/lib/homelab/root-only/site.json"):
                    self.assertIn("bash /var/lib/homelab/root-only/scripts/root-only.sh /var/lib/homelab/root-only/site.json", steps[i]["run"])
                    for f in ("../home/scripts/compat-check.py", "../home/scripts/guest-firewall.py",
                              "../home/schemas/site.schema.json"):
                        self.assertIn(f, steps[i]["run"])
                for i in runs(steps, "while read -r g"):
                    self.assertIn(PLAIN_GUEST, steps[i]["run"])

    def test_the_shared_steps_are_the_actions_and_no_job_holds_a_copy(self):
        doc, s = action(SITE_HOSTS_ACTION)
        self.assertEqual(doc["outputs"], {k: {"description": doc["outputs"][k]["description"], "value": f"${{{{ steps.site.outputs.{k} }}}}"}
                                          for k in ("hosts", "tf_host")})
        self.assertEqual(s["id"], "site")
        for name in (PLAN_WF, APPLY_WF):
            text = (WF / name).read_text()
            for needle in ("tailscale ip -4", "runner-tailnet.sh up", 'site["state_host"]', "sed -n 's/^import //p'"):
                self.assertNotIn(needle, text, name)
        for name, j, steps in terraform_jobs():
            with self.subTest(name=name, job=j):
                site, join = runs(steps, 'site["state_host"]'), runs(steps, "runner-tailnet.sh up")
                self.assertEqual((len(site), len(join)), (1, 1))
                self.assertLess(site[0], join[0])
                self.assertLess(join[0], min(runs(steps, TF_RUN)))

    def test_plan_gates_and_names_restarts(self):
        for name, j, steps in terraform_jobs():
            if j != "plan":
                continue
            with self.subTest(name=name):
                plan_ = runs(steps, f'{TF_RUN} "$SITE" plan')
                gate = runs(steps, "../home/scripts/summary.py gate")
                check = runs(steps, "--check")
                notice = runs(steps, "../home/scripts/restart-notice.py")
                self.assertTrue(plan_ and gate and check and notice)
                self.assertLess(plan_[0], gate[0])
                self.assertLessEqual(gate[0], check[0])
                self.assertEqual("--temp" in steps[plan_[0]]["run"], name == PLAN_WF)
                self.assertEqual('--target "$TARGET"' in steps[plan_[0]]["run"] + steps[gate[0]]["run"], name == APPLY_WF)
        plan_job = workflow(APPLY_WF)["jobs"]["plan"]
        plan_step = next(s for s in plan_job["steps"] if s.get("id") == "plan")
        self.assertTrue("plan.sha256" in plan_step["run"] and '>> "$GITHUB_OUTPUT"' in plan_step["run"])

    def test_apply_applies_the_plan_it_read_then_root_only(self):
        steps = workflow(APPLY_WF)["jobs"]["apply"]["steps"]
        # The typed hash and this run's commit of the caller: tf-run.sh applies only the plan admitted with both.
        (apply_,) = runs(steps, f'{TF_RUN} "$SITE" apply "$PLAN" "$(git -C .. rev-parse HEAD)"')
        self.assertEqual(steps[apply_]["env"]["PLAN"], "${{ inputs.plan_sha256 }}")
        root_only = runs(steps, "root-only.sh /var/lib/homelab/root-only/site.json")
        self.assertTrue(root_only and min(root_only) > apply_)
        self.assertNotIn("--check", steps[root_only[0]]["run"])
        self.assertEqual(workflow(APPLY_WF)["jobs"]["apply"]["outputs"], {"host_key": "${{ steps.first-contact.outputs.host_key }}"})

    def test_first_contact_after_the_host_keys_before_the_compare_with_the_join_key_on_stdin_only(self):
        steps = workflow(APPLY_WF)["jobs"]["apply"]["steps"]
        (at,) = [i for i, s in enumerate(steps) if s.get("id") == "first-contact"]
        fc = steps[at]
        self.assertEqual(fc["if"], "inputs.first_contact")
        self.assertEqual(fc["env"]["TARGET"], "${{ inputs.target_guest }}")
        self.assertTrue(max(runs(steps, "guest-host-key.sh")) < at < runs(steps, "bash -s compare < ")[0])
        self.assertEqual(fingerprint_problems(steps, "first-contact.sh"), [])
        self.assertEqual(fc["run"].strip().splitlines()[-1], "} " + JOB_LOG)
        self.assertIn('echo "host_key=$type $blob" >> "$GITHUB_OUTPUT"', fc["run"])
        trap = "trap 'rm -f \"$RUNNER_TEMP/join.json\"' EXIT"
        self.assertNotIn("auth-key", yaml.safe_dump(steps))
        # The join key leaves join.json only through jq into ssh's stdin; it is decrypted only for the guard.
        uses = [line.strip() for s in steps for line in s.get("run", "").splitlines() if "join.json" in line]
        self.assertEqual(uses, ['(umask 077 && sops decrypt --output-type json "$join" > "$RUNNER_TEMP/join.json")',
                                '(umask 077 && jq -s . "$RUNNER_TEMP/ci.json" "$RUNNER_TEMP/join.json" > "$RUNNER_TEMP/guard.json")',
                                trap, 'if [ -f "$RUNNER_TEMP/join.json" ]; then',
                                'jq -er .tailscale_authkey "$RUNNER_TEMP/join.json" | ssh_to "$node" "sudo bash '
                                '/var/lib/homelab/first-contact/run/first-contact.sh $SITE $TARGET" \\', GUARD_TRAP])
        guard = next(s for s in steps if "guard.json" in s.get("run", "") and "sops decrypt" in s.get("run", ""))
        self.assertLess(steps.index(guard), at)
        self.assertEqual(guard["env"]["FIRST_CONTACT"], "${{ inputs.first_contact }}")


class SshLib(unittest.TestCase):
    """One copy of ssh_to and plain, scripts/ssh-lib.sh: a step that calls either sources it first and defines neither."""

    LIB = ". ../home/scripts/ssh-lib.sh"

    def test_no_workflow_or_action_defines_them_and_every_step_that_calls_one_sources_the_file_first(self):
        called = 0
        files = {f: [s for j in yaml.safe_load(f.read_text())["jobs"].values() for s in j.get("steps", [])] for f in sorted(WF.glob("*.yml"))}
        files.update({f: yaml.safe_load(f.read_text())["runs"]["steps"] for f in sorted(ACTIONS.glob("*/action.yml"))})
        for f, steps in files.items():
            self.assertIsNone(re.search(r"\b(ssh_to|plain)\(\)", f.read_text()), f.name)
            for s in steps:
                lines = [line.strip() for line in s.get("run", "").splitlines()]
                calls = [i for i, line in enumerate(lines) if re.search(r"(^|\| |\$\()(ssh_to|plain) ", line)]
                if calls:
                    called += 1
                    self.assertIn(self.LIB, lines, s["name"])
                    self.assertLess(lines.index(self.LIB), calls[0], s["name"])
                else:
                    self.assertNotIn(self.LIB, lines, s.get("name"))
        self.assertEqual(called, 6)

    def run_lib(self, script, env=None):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for sub in ("bin", "platform", "home", "tmp"):
            (d / sub).mkdir()
        (d / "home/scripts").symlink_to(ROOT / "scripts")
        (d / "bin/ssh").write_text(FAKE_SSH)
        (d / "bin/ssh").chmod(0o755)
        (d / "tmp/addresses.json").write_text('{"pve": "100.64.0.1"}')
        (d / "tmp/other.json").write_text('{"pve": "100.64.0.9"}')
        r = subprocess.run(["bash", "-euo", "pipefail", "-c", f"{self.LIB}\n{script}"], cwd=d / "platform",
                           env=child_env({"PATH": f"{d / 'bin'}:{caller_path()}", "D": str(d), "RUNNER_TEMP": str(d / "tmp"),
                                          "PLATFORM_INSTANCE_DIR": "../inst", **(env or {})}),
                           capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
        return r, (d / "ssh.args").read_text().splitlines() if (d / "ssh.args").exists() else []

    def test_ssh_to_pins_the_hosts_key_and_reads_its_address_from_the_jobs_file_or_the_one_named(self):
        for env, address in (({}, "100.64.0.1"), ({"SSH_ADDRESSES": "../tmp/other.json"}, "100.64.0.9")):
            with self.subTest(env=env):
                r, calls = self.run_lib('ssh_to pve "sudo true" x', env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(calls, ["-o HostKeyAlias=pve -o StrictHostKeyChecking=yes -o UserKnownHostsFile=../inst/inventory/known_hosts "
                                         f"homelab@{address} sudo true x"])

    def test_plain_stops_the_step_on_a_kind_vmid_or_node_that_is_not_plain(self):
        for words, rc in (("lxc 101 pve-a", 0), ("vm 9 n1", 0), ("qemu 101 pve", 1), ("lxc 10x pve", 1), ("lxc 101 'pve;id'", 1), ("lxc 101 ''", 1)):
            with self.subTest(words=words):
                r, _ = self.run_lib(f"plain {words}; echo after")
                self.assertEqual((r.returncode, "after" in r.stdout, "not plain" in r.stdout), (rc, rc == 0, rc != 0), r.stdout + r.stderr)


AFTER_APPLY = "always() && (steps.apply.outcome == 'success' || steps.apply.outcome == 'failure' || steps.apply.outcome == 'cancelled')"
ROOT_ONLY_STEP = "Root-only settings on each managed guest (or the target), on its node; added only, never restarted"
HOST_KEYS_STEP = "Host keys of adopted guests not yet pinned, read inside each guest (for the summary)"
EXAMPLE_SITE = ROOT / "examples/instance-home/nodes/example.yml"
GUEST_KEY = yaml.safe_load(EXAMPLE_SITE.read_text())["ssh_public_key"]  # the example's throwaway key
KEYS_SSH = """#!/bin/sh
printf '%s\\n' "$*" >> "$D/ssh.args"
case "$*" in
  *"pvesh get /cluster/resources"*) cat "$D/resources.json" ;;
  *) cat > /dev/null; printf '%s\\n' "$GUEST_KEY" ;;
esac
"""


class AfterApply(unittest.TestCase):
    """An apply that fails has dropped its plan and may have created some guests: a plan made after it, saved nowhere,
    goes into the summary, and each guest Proxmox holds still gets its root-only settings."""

    def setUp(self):
        self.steps = workflow(APPLY_WF)["jobs"]["apply"]["steps"]
        (self.apply,) = [i for i, s in enumerate(self.steps) if s.get("id") == "apply"]

    def test_a_plan_follows_the_apply_done_or_failed_and_never_fails_the_job(self):
        self.assertIn(f'{TF_RUN} "$SITE" apply ', self.steps[self.apply]["run"])
        self.assertNotIn("if", self.steps[self.apply])
        after = self.steps[self.apply + 1]
        self.assertEqual(after["if"], AFTER_APPLY)
        self.assertEqual(after["env"]["TF_RUN_OUT"], "${{ runner.temp }}/tf-after")
        self.assertEqual([line.strip() for line in after["run"].splitlines()],
                         [f'bash {TF_RUN} "$SITE" plan --temp < /dev/null {JOB_LOG} \\',
                          f'|| echo "no plan after the apply (above); the apply\'s own result stands" {JOB_LOG}'])
        (summary,) = runs(self.steps, "summary.py render")
        self.assertIn('--apply-log "$RUNNER_TEMP/tf-apply/log" --after-plan "$RUNNER_TEMP/tf-after/plan.txt"', self.steps[summary]["run"])
        with tempfile.TemporaryDirectory() as d:
            for sub in ("platform", "home/scripts", "tmp"):
                Path(d, sub).mkdir(parents=True)
            Path(d, "home/scripts/tf-run.sh").write_text('echo "ran $*"; echo "Error: no API"; exit 1\n')
            r = subprocess.run(argv(APPLY_WF, after, "apply"), cwd=Path(d, "platform"), capture_output=True, text=True, check=False,
                               env=child_env({"SITE": "example", "RUNNER_TEMP": str(Path(d, "tmp"))}))
            self.assertEqual((r.returncode, r.stdout + r.stderr), (0, ""))
            self.assertEqual(Path(d, "tmp/job.log").read_text(), "ran example plan --temp\nError: no API\n"
                             "no plan after the apply (above); the apply's own result stands\n")

    def test_only_the_plan_and_the_root_only_step_run_after_a_failed_apply(self):
        (compare,) = runs(self.steps, "bash -s compare < ")
        always = {s["name"]: s["if"] for s in self.steps[self.apply + 1:compare] if "always()" in str(s.get("if", ""))}
        self.assertEqual(always, {self.steps[self.apply + 1]["name"]: AFTER_APPLY, ROOT_ONLY_STEP: AFTER_APPLY})
        root_only = next(s for s in self.steps if s.get("name") == ROOT_ONLY_STEP)
        self.assertEqual(root_only["env"]["APPLIED"], "${{ steps.apply.outcome }}")
        self.assertIn('held=(); [ "$APPLIED" = success ] || held=(--held)', root_only["run"])

    def run_root_only(self, applied, held):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for sub in ("bin", "platform", "home", "tmp", "inst/nodes"):
            (d / sub).mkdir(parents=True)
        for sub in ("scripts", "schemas"):
            (d / "home" / sub).symlink_to(ROOT / sub)
        (d / "bin/ssh").write_text(KEYS_SSH)
        (d / "bin/ssh").chmod(0o755)
        shutil.copy(EXAMPLE_SITE, d / "inst/nodes/example.yml")
        (d / "tmp/addresses.json").write_text('{"pve": "100.64.0.1"}')
        (d / "resources.json").write_text(json.dumps([{"vmid": 101, "node": "pve"}] if held else []))
        s = next(x for x in self.steps if x.get("name") == ROOT_ONLY_STEP)
        r = subprocess.run(argv(APPLY_WF, s, "apply"), cwd=d / "platform", capture_output=True, text=True, check=False,
                           env=child_env({"PATH": f"{d / 'bin'}:{caller_path()}", "D": str(d), "GUEST_KEY": "added db tun", "SITE": "example",
                                          "TARGET": "db", "TF_HOST": "pve", "APPLIED": applied, "RUNNER_TEMP": str(d / "tmp"),
                                          "PLATFORM_INSTANCE_DIR": "../inst"}))
        self.assertEqual(r.stdout + r.stderr, "")
        return r.returncode, (d / "ssh.args").read_text().splitlines(), (d / "tmp/job.log").read_text(), d

    def test_root_only_settings_reach_each_guest_proxmox_holds_after_an_apply_that_did_not_end_well(self):
        for applied in ("failure", "cancelled"):
            with self.subTest(applied=applied):
                rc, calls, log, d = self.run_root_only(applied, held=True)
                self.assertEqual((rc, len(calls)), (0, 2), log)
                self.assertTrue(calls[1].endswith("root-only.sh /var/lib/homelab/root-only/site.json db"), calls)
                self.assertEqual((d / "tmp/root-only.txt").read_text(), "added db tun\n")
                rc, calls, log, d = self.run_root_only(applied, held=False)
                self.assertEqual((rc, len(calls)), (0, 1), log)
                self.assertIn("db (vmid 101): Proxmox holds no such guest", log)
                self.assertEqual((d / "tmp/where.txt").read_text(), "")

    def test_after_an_apply_that_ended_well_a_guest_proxmox_does_not_hold_still_fails_the_step(self):
        rc, calls, log, _ = self.run_root_only("success", held=True)
        self.assertEqual((rc, len(calls)), (0, 2), log)
        rc, calls, log, _ = self.run_root_only("success", held=False)
        self.assertNotEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("db (vmid 101) runs on no host of the site", log)


class HostKeys(unittest.TestCase):
    """The apply job's step that reads the host keys of adopted guests not yet pinned, run whole against a fake node."""

    def run_keys_step(self, inventory=True):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        for sub in ("bin", "platform", "home", "tmp", "inst/nodes", "inst/inventory"):
            (d / sub).mkdir(parents=True)
        (d / "home/scripts").symlink_to(ROOT / "scripts")
        (d / "bin/ssh").write_text(KEYS_SSH)
        (d / "bin/ssh").chmod(0o755)
        shutil.copy(EXAMPLE_SITE, d / "inst/nodes/example.yml")
        if inventory:  # db is adopted and configured, and its key is not pinned yet
            (d / "inst/inventory/hosts.yml").write_text("all:\n  hosts:\n    db: {}\n    app-staging: {}\n    app: {}\n")
            (d / "inst/inventory/known_hosts").write_text(f"app {GUEST_KEY}\napp-staging {GUEST_KEY}\n")
        (d / "tmp/addresses.json").write_text('{"pve": "100.64.0.1"}')
        (d / "resources.json").write_text(json.dumps([{"vmid": v, "node": "pve"} for v in (101, 105, 110, 111)]))
        s = next(x for x in workflow(APPLY_WF)["jobs"]["apply"]["steps"] if x.get("name") == HOST_KEYS_STEP)
        r = subprocess.run(argv(APPLY_WF, s, "apply"), cwd=d / "platform",
                           env=child_env({"PATH": f"{d / 'bin'}:{caller_path()}", "D": str(d), "GUEST_KEY": GUEST_KEY, "SITE": "example",
                                          "TF_HOST": "pve", "RUNNER_TEMP": str(d / "tmp"), "PLATFORM_INSTANCE_DIR": "../inst"}),
                           capture_output=True, text=True, check=False)
        calls = (d / "ssh.args").read_text().splitlines() if (d / "ssh.args").exists() else []
        return r, calls, d

    def test_one_adopted_guest_missing_its_key_has_it_read(self):
        r, calls, d = self.run_keys_step()
        log = (d / "tmp/job.log").read_text()
        self.assertEqual(r.returncode, 0, log)
        self.assertEqual((d / "tmp/where.txt").read_text(), "db lxc 101 pve 100.64.0.1\n")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].endswith("homelab@100.64.0.1 sudo bash -s -- lxc 101"), calls)
        self.assertEqual((d / "tmp/host-keys/db").read_text(), GUEST_KEY + "\n")

    def test_a_missing_keys_crash_fails_the_step(self):
        r, calls, d = self.run_keys_step(inventory=False)
        log = (d / "tmp/job.log").read_text()
        self.assertNotEqual(r.returncode, 0, log)
        self.assertNotIn("every adopted guest's host key is pinned", log)
        self.assertEqual(calls, [])


class HomeJobs(unittest.TestCase):
    """home-play.yml and home-backup-host.yml: production (deploy key, tag:ci) or a node's environment."""

    def test_inputs_and_secrets(self):
        for name in HOME:
            call = workflow(name)[True]["workflow_call"]
            with self.subTest(name=name):
                self.assertNotIn("secrets", call)
                self.assertEqual((call["inputs"]["environment"]["default"], call["inputs"]["site"]["default"]), ("production", ""))
                self.assertEqual(call["inputs"]["host"].get("required", False), name == BACKUP_WF)  # a play's workflow says for its own
                self.assertEqual(workflow(name)["permissions"], {"contents": "read"})
                text = yaml.safe_dump(job(name)["steps"])
                self.assertEqual(sorted(set(re.findall(r"secrets\.(\w+)", text))),
                                 ["DEPLOY_SSH_KEY", "NODE_SSH_KEY", "SOPS_AGE_SSH_PRIVATE_KEY"])
                self.assertNotIn("GITHUB_TOKEN", text)
                self.assertEqual(step(name, CREDENTIALS_STEP + "; production's deploy key or the node's key, never both")["with"], GUEST_KEYS)
        given = workflow(PLAY_WF)[True]["workflow_call"]["inputs"]
        self.assertEqual({k: (given[k]["type"], given[k].get("required", False), given[k].get("default")) for k in PLAY_INPUTS}, PLAY_INPUTS)

    def test_the_inputs_and_the_site_files_are_checked_before_any_secret(self):
        for name in HOME:
            title = BACKUP_INPUTS if name == BACKUP_WF else HOME_INPUTS
            steps = job(name)["steps"]
            titles = [s.get("name") for s in steps]
            first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
            setup = next(i for i, s in enumerate(steps) if s.get("uses") == "./platform/.github/actions/setup")
            (valid,) = runs(steps, SITES_CHECK)
            (peer,) = [i for i, s in enumerate(steps) if s.get("id") == "peer"]
            with self.subTest(name=name):
                self.assertTrue(titles.index(title) < setup < valid < peer < first_secret)
                self.assertEqual(steps[valid]["if"], "inputs.environment != 'production'")
                self.assertNotIn("if", steps[peer])
                self.assertEqual(steps[peer]["run"].strip(), 'python3 ../home/scripts/guest-facts.py --peer "$PLATFORM_INSTANCE_DIR" '
                                                             '"$ENVIRONMENT" "$SITE" "$HOST" >> "$GITHUB_OUTPUT"')
                join = next(s for s in steps if s.get("id") == "ts")
                self.assertEqual(join["env"], {"PEER": "${{ steps.peer.outputs.name }}"})
                self.assertEqual(re.findall(r"runner-tailnet\.sh up .*", join["run"]),
                                 ['runner-tailnet.sh up ci "$PEER"',
                                  'runner-tailnet.sh up key "secrets/nodes/$SITE/ci-authkey.sops.yaml" tailscale_authkey "$PEER"'])
        for label, name, _, _, own in guest_runs():
            s = step(name, BACKUP_INPUTS if name == BACKUP_WF else HOME_INPUTS)
            optional = bool(own.get("GROUP"))  # only a play with a group runs without a host
            cases = (("production", "", "db", 0), ("production", "", "", 0 if optional else 1), ("proxmox-example", "example", "vault", 0),
                     ("proxmox-example", "example", "", 1), ("proxmox-other", "example", "vault", 1), ("proxmox-nosite", "nosite", "x", 1),
                     ("proxmox-", "", "x", 1), ("staging", "", "db", 1), ("production", "", "db;x", 1), ("production", "", "-db", 1))
            for env_, site, host, rc in cases:
                rc = 1 if name == BACKUP_WF and env_ == "production" else rc  # backup is a secrets: node guest
                with self.subTest(name=label, env=env_, site=site, host=host), tempfile.TemporaryDirectory() as d:
                    Path(d, "inst/nodes").mkdir(parents=True)
                    Path(d, "inst/nodes/example.yml").write_text("site: example\n")
                    r = subprocess.run(argv(name, s), cwd=d,
                                       env=child_env({"ENVIRONMENT": env_, "SITE": site, "HOST": host,
                                                      "PLATFORM_INSTANCE_DIR": str(Path(d, "inst")), **own}),
                                       capture_output=True, text=True, check=False)
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)

    def test_home_play_runs_only_a_guest_play_with_an_address_variable_the_plays_read_and_a_plain_group(self):
        """proxmox-host.yml and backup.yml have their own workflows and guards: no input of home-play.yml reaches them."""
        s = step(PLAY_WF, HOME_INPUTS)
        good = {"PLAY": "db", "ADDRESS": "db_tailnet_address", "GROUP": "database"}
        cases = [({}, 0)] + [({"PLAY": x}, 1) for x in ("proxmox-host", "backup", "guest-update", "", "../playbooks/db", "db.yml", "db\nx", "DB")] \
            + [({"ADDRESS": x}, 1) for x in ("ansible_user", "ansible_ssh_common_args", "", "ansible_host x=y", "ansible_host\nx")] \
            + [({"GROUP": x}, 1) for x in ("data base", "all:!db", "-x", "database\nx", "Database")] + [({"GROUP": ""}, 0)]
        for given, rc in cases:
            with self.subTest(given=given), tempfile.TemporaryDirectory() as d:
                r = subprocess.run(argv(PLAY_WF, s), cwd=d, capture_output=True, text=True, check=False, env=child_env(
                    {"ENVIRONMENT": "production", "SITE": "", "HOST": "db", "PLATFORM_INSTANCE_DIR": d, **good, **given}))
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertEqual("nothing ran" in r.stdout, rc != 0)

    def test_a_play_of_another_repository_is_the_callers_owners_at_a_full_commit(self):
        """The repository gets no key and no environment of its own: the run is the caller's, and it is checked out after the
        inputs are checked."""
        s = step(PLAY_WF, HOME_INPUTS)
        good = {"PLAY": "sample", "CODE_REPOSITORY": "o/guest", "CODE_REF": "a" * 64}
        cases = [({}, 0), ({"CODE_REF": "a" * 40}, 0), ({"PLAY": "guest"}, 0)] \
            + [({"PLAY": x}, 1) for x in ("", "../playbooks/db", "a/b", "sample.yml", "sample\nx", "-x")] \
            + [({"CODE_REPOSITORY": x}, 1) for x in ("", "other/guest", "o", "o/", "o/a/b", "o/guest\nx", "o/guest x", "O/guest")] \
            + [({"CODE_REF": x}, 1) for x in ("", "main", "a" * 39, "a" * 41, "A" * 40, "refs/heads/main", "a" * 64 + "\nx")]
        for given, rc in cases:
            with self.subTest(given=given), tempfile.TemporaryDirectory() as d:
                r = subprocess.run(argv(PLAY_WF, s), cwd=d, capture_output=True, text=True, check=False, env=child_env(
                    {"ENVIRONMENT": "production", "SITE": "", "HOST": "vm-1", "PLATFORM_INSTANCE_DIR": d, "ADDRESS": "ansible_host",
                     "GROUP": "", "GITHUB_REPOSITORY_OWNER": "o", **good, **given}))
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertEqual("nothing ran" in r.stdout, rc != 0)
        steps = job(PLAY_WF)["steps"]
        (at,) = [i for i, x in enumerate(steps) if (x.get("with") or {}).get("path") == "code"]
        self.assertEqual((steps[at]["uses"], steps[at]["if"], steps[at]["with"]), (CHECKOUT, "inputs.code_repository != ''", {
            "repository": "${{ inputs.code_repository }}", "ref": "${{ inputs.code_ref }}", "path": "code", "persist-credentials": False}))
        self.assertGreater(at, [x.get("name") for x in steps].index(HOME_INPUTS))
        self.assertLess(at, next(i for i, x in enumerate(steps) if "secrets." in yaml.safe_dump(x)))

    def test_a_play_of_another_repository_runs_from_its_tree_and_update_from_this_one(self):
        for mode, want in (("check", "../code/playbooks/sample.yml"), ("converge", "../code/playbooks/sample.yml"),
                           ("update", "../home/playbooks/guest-update.yml")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                fake = Path(d, "bin/ansible-playbook")
                fake.parent.mkdir()
                fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                fake.chmod(0o755)
                r = subprocess.run(argv(PLAY_WF, play_step(PLAY_WF)), cwd=d, capture_output=True, text=True, check=False, env=child_env(
                    {"PEER_IP": "100.64.0.9", "MODE": mode, "HOST": "vm-1", "ENVIRONMENT": "production", "RUNNER_TEMP": d,
                     **play_env({"playbook": "sample", "code_repository": "o/guest", "code_ref": "a" * 40}),
                     "ARGS_FILE": str(Path(d, "args")), "PATH": f"{fake.parent}:{caller_path()}"}))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(Path(d, "args").read_text().splitlines()[0], want)

    def test_the_header_comment_is_two_lines_at_most(self):
        for name in (*HOME, FACTS_WF):
            with self.subTest(name=name):
                lines = (WF / name).read_text().splitlines()
                at = lines.index(f"name: {name.removesuffix('.yml')}")
                header = [line for line in lines[at + 1:lines.index("on:")] if line.strip()]
                self.assertTrue(all(line.startswith("# ") for line in header))
                self.assertLessEqual(len(header), 2)

    def test_no_job_reaches_a_proxmox_host(self):
        # Guests only: nothing here runs on a node as root, so there is no root-access fingerprint to wrap.
        for name in HOME:
            self.assertEqual([n for n in ("pct ", "qm ", "pvesh", FINGERPRINT) if n in (WF / name).read_text()], [], name)
        for name in HOME:
            with self.subTest(name=name):
                self.assertEqual(job(name)["steps"][-1]["if"], "always()")
                self.assertIn("runner-tailnet.sh down", job(name)["steps"][-1]["run"])


class GuestPlays(unittest.TestCase):
    """home-guest.yml: a caller names a site and a guest; guest-facts.py's one table says which plays it gets and how
    home-play.yml is called for each. A new kind of guest is a playbook and a row there, not a caller."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("guest_facts", ROOT / "scripts/guest-facts.py")
        self.facts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.facts)

    def test_the_table_names_every_guest_play_once_with_what_home_play_takes(self):
        runs = [run for _, _, run in self.facts.PLAYS if run]
        self.assertEqual({run["playbook"]: run for run in runs}, PLAYS)
        self.assertEqual(len(runs), len(PLAYS))
        self.assertEqual([p for _, p, run in self.facts.PLAYS if run is None], ["backup-host"])  # home-backup-host.yml runs it
        for column in (0, 1):
            self.assertEqual(len({row[column] for row in self.facts.PLAYS}), len(self.facts.PLAYS))
        inputs = workflow(PLAY_WF)[True]["workflow_call"]["inputs"]
        self.assertEqual(self.facts.RUN, {k: inputs[k]["default"] for k in ("address_variable", "host_group", "timeout_minutes")})

    def test_it_takes_a_site_and_a_guest_and_holds_no_secret_environment_or_step(self):
        doc = workflow(GUEST_WF)
        self.assertEqual(set(doc[True]), {"workflow_call"})
        self.assertEqual({k: (v["type"], v.get("required", False), v.get("default")) for k, v in doc[True]["workflow_call"]["inputs"].items()},
                         {"instance_path": ("string", False, "."), "site": ("string", True, None), "guest": ("string", True, None),
                          "platform_repository": ("string", True, None), "platform_ref": ("string", True, None),
                          "mode": ("string", False, "check"), "checkout": ("string", False, "sha"),
                          "allowed_refs": ("string", False, "refs/heads/main")})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertNotIn("concurrency", doc)  # the caller's
        self.assertEqual(list(doc["jobs"]), ["ref", "facts", "guest", "plays", "code", "backup"])
        for name, j in doc["jobs"].items():
            if name == "ref":
                continue
            self.assertFalse({"steps", "environment", "runs-on"} & set(j))
        self.assertNotIn("secrets.", (WF / GUEST_WF).read_text())

    def test_the_guest_play_runs_first_and_the_rest_as_the_facts_give_them(self):
        jobs = workflow(GUEST_WF)["jobs"]
        pin = {"instance_path": "${{ inputs.instance_path }}", "platform_repository": "${{ inputs.platform_repository }}",
               "platform_ref": "${{ inputs.platform_ref }}"}
        self.assertEqual(jobs["facts"], {"needs": "ref", "uses": f"./.github/workflows/{FACTS_WF}",
                                         "with": {**pin, "site": "${{ inputs.site }}", "guest": "${{ inputs.guest }}"}})
        one = {**pin, "environment": "${{ needs.facts.outputs.environment }}", "site": "${{ inputs.site }}", "mode": "${{ inputs.mode }}",
               "checkout": "${{ inputs.checkout }}", "host": "${{ needs.facts.outputs.alias }}",
               "allowed_refs": "${{ inputs.allowed_refs }}"}
        self.assertEqual(jobs["guest"], {"needs": ["ref", "facts"], "if": "contains(fromJSON(needs.facts.outputs.plays), 'guest')",
                                         "uses": f"./.github/workflows/{PLAY_WF}", "with": {**one, "playbook": "guest"}, "secrets": "inherit"})
        plays = jobs["plays"]
        self.assertEqual((plays["needs"], plays["uses"], plays["secrets"]), (["ref", "facts", "guest"], f"./.github/workflows/{PLAY_WF}", "inherit"))
        self.assertEqual(plays["strategy"], {"fail-fast": False, "matrix": {"run": "${{ fromJSON(needs.facts.outputs.runs) }}"}})
        self.assertEqual(plays["with"], {**one, **{k: f"${{{{ matrix.run.{k} }}}}" for k in ("playbook", *self.facts.RUN)}})
        # update upgrades packages whatever the play (the guest job does it once); an empty matrix is an error, not a skip.
        for needle in ("!cancelled()", "inputs.mode != 'update'", "needs.facts.outputs.runs != '[]'", "needs.facts.result == 'success'",
                       "(needs.guest.result == 'success' || needs.guest.result == 'skipped')"):
            self.assertIn(needle, plays["if"])
        self.assertEqual(set(plays["with"]) - set(workflow(PLAY_WF)[True]["workflow_call"]["inputs"]), set())

    def test_a_play_of_another_repository_runs_last_and_the_backup_vm_through_its_own_workflow(self):
        jobs = workflow(GUEST_WF)["jobs"]
        one = {"instance_path": "${{ inputs.instance_path }}", "platform_repository": "${{ inputs.platform_repository }}",
               "platform_ref": "${{ inputs.platform_ref }}", "environment": "${{ needs.facts.outputs.environment }}",
               "site": "${{ inputs.site }}", "mode": "${{ inputs.mode }}", "checkout": "${{ inputs.checkout }}",
               "host": "${{ needs.facts.outputs.alias }}", "allowed_refs": "${{ inputs.allowed_refs }}"}
        code = jobs["code"]
        self.assertEqual((code["needs"], code["uses"], code["secrets"]), (["ref", "facts", "guest", "plays"], f"./.github/workflows/{PLAY_WF}", "inherit"))
        self.assertEqual(code["with"], {**one, "playbook": "${{ needs.facts.outputs.code_playbook }}",
                                        "code_repository": "${{ needs.facts.outputs.code_repository }}",
                                        "code_ref": "${{ needs.facts.outputs.code_ref }}"})
        for needle in ("needs.ref.result == 'success' && !cancelled()", "inputs.mode != 'update'", "needs.facts.outputs.code_repository != ''",
                       "(needs.guest.result == 'success' || needs.guest.result == 'skipped')",
                       "(needs.plays.result == 'success' || needs.plays.result == 'skipped')"):
            self.assertIn(needle, code["if"])
        self.assertEqual(jobs["backup"], {"needs": ["ref", "facts"], "if": "contains(fromJSON(needs.facts.outputs.plays), 'backup-host')",
                                          "uses": f"./.github/workflows/{BACKUP_WF}", "with": one, "secrets": "inherit"})
        self.assertEqual(set(one) - set(workflow(BACKUP_WF)[True]["workflow_call"]["inputs"]), set())


class GuestFacts(unittest.TestCase):
    """home-guest-facts.yml: add-guest's facts about one guest, from the caller's newest main; no environment, no secret."""

    def test_inputs_outputs_and_no_secret(self):
        doc = workflow(FACTS_WF)
        self.assertEqual(set(doc[True]), {"workflow_call"})
        call = doc[True]["workflow_call"]
        self.assertEqual(set(call), {"inputs", "outputs"})
        self.assertEqual({k: (v["type"], v.get("required", False), v.get("default")) for k, v in call["inputs"].items()},
                         {"instance_path": ("string", False, "."), "site": ("string", True, None), "guest": ("string", True, None),
                          "platform_repository": ("string", True, None), "platform_ref": ("string", True, None)})
        keys = ["tag", "recipients", "alias", "tailnet_name", "environment", "plays", "runs", "code_repository", "code_ref", "code_playbook",
                "configure"]
        self.assertEqual({k: v["value"] for k, v in call["outputs"].items()}, {k: f"${{{{ jobs.facts.outputs.{k} }}}}" for k in keys})
        self.assertEqual(job(FACTS_WF)["outputs"], {k: f"${{{{ steps.facts.outputs.{k} }}}}" for k in keys})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertNotIn("environment", job(FACTS_WF))
        self.assertNotIn("concurrency", job(FACTS_WF))
        self.assertNotIn("secrets.", (WF / FACTS_WF).read_text())

    def test_three_trees_the_caller_at_main_then_compat_check_then_the_facts(self):
        steps = job(FACTS_WF)["steps"]
        self.assertEqual([steps[i]["uses"] for i in (0, 1, 3)], [CHECKOUT] * 3)
        self.assertEqual([steps[i]["with"] for i in (0, 1, 3)], [{"ref": "main", "persist-credentials": False}, *TREES[1:]])
        self.assertEqual(steps[2], PIN)
        self.assertEqual(steps[4]["uses"], "./platform/.github/actions/setup")
        self.assertEqual(steps[5]["run"].strip(), SITES_CHECK)
        self.assertEqual(steps[6]["id"], "facts")
        self.assertEqual(steps[6]["run"].strip(),
                         'python3 ../home/scripts/guest-facts.py "$PLATFORM_INSTANCE_DIR" "$SITE" "$GUEST" >> "$GITHUB_OUTPUT"')
        self.assertEqual(len(steps), 7)


class HomeCheck(unittest.TestCase):
    def test_it_is_called_with_the_instance_path_and_the_platform_pin_and_reads(self):
        doc = workflow(CHECK_WF)
        self.assertEqual(set(doc[True]), {"workflow_call"})
        call = doc[True]["workflow_call"]
        self.assertEqual(set(call), {"inputs"})
        self.assertEqual({k: (v["type"], v.get("required", False), v.get("default")) for k, v in call["inputs"].items()},
                         {"instance_path": ("string", False, "."), "platform_repository": ("string", True, None),
                          "platform_ref": ("string", True, None)})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertNotIn("concurrency", doc)
        j = job(CHECK_WF)
        self.assertNotIn("environment", j)
        self.assertNotIn("secrets.", (WF / CHECK_WF).read_text())

    def test_three_trees_the_platform_with_its_tags(self):
        steps = job(CHECK_WF)["steps"]
        checkouts = [steps[i] for i in (0, 1, 3)]
        self.assertEqual([s["uses"] for s in checkouts], [CHECKOUT] * 3)
        self.assertEqual([s.get("uses") for s in steps].count(CHECKOUT), 3)
        self.assertEqual([s["with"] for s in checkouts],
                         [{"persist-credentials": False}, TREES[1], TREES[2] | {"fetch-depth": 0}])
        self.assertEqual(steps[2], PIN)
        self.assertEqual([s["uses"] for s in steps if str(s.get("uses", "")).startswith("./")], [PIN_ACTION, SETUP])
        # the instance in the caller's tree, for the setup action, which resolves it from platform/
        self.assertEqual(job(CHECK_WF)["env"], {"PLATFORM_INSTANCE_DIR": "../${{ inputs.instance_path }}"})

    def test_it_runs_compat_check_from_the_home_tree_last(self):
        last = job(CHECK_WF)["steps"][-1]
        self.assertEqual(last["env"], {"INSTANCE": "${{ inputs.instance_path }}"})
        self.assertEqual(last["run"].strip(), 'python3 home/scripts/compat-check.py "$INSTANCE" home/compat.yml platform')
        self.assertNotIn("working-directory", last)
        self.assertTrue((ROOT / "scripts/compat-check.py").is_file())

    def test_ci_calls_it_on_the_example_whose_caller_pins_ci_platform_sha(self):
        """compat-check.py refuses a platform checkout that is not at the callers' pin: CI's is at compat.yml's
        ci_platform_sha, so the example's caller names that commit, commented with ci_platform."""
        compat = yaml.safe_load((ROOT / "compat.yml").read_text())
        called = workflow("ci.yml")["jobs"]["home-check"]
        self.assertEqual(called, {"needs": ["pin", "verdict"], "if": OWN_FULL, "uses": f"./.github/workflows/{CHECK_WF}", "with": {
            "instance_path": "examples/instance-home", "platform_repository": "${{ github.repository_owner }}/homelab-platform",
            "platform_ref": "${{ needs.pin.outputs.sha }}"}})
        callers = ROOT / called["with"]["instance_path"] / ".github/workflows"
        pins = re.findall(r"^\s*uses:\s*[\w.-]+/[\w.-]+/\.github/workflows/platform-[\w.-]+\.yml@(\S+)  # (\S+)$",
                          "".join(f.read_text() for f in sorted(callers.glob("*.yml"))), re.M)
        self.assertEqual(pins, [(compat["ci_platform_sha"], compat["ci_platform"])])
        self.assertEqual([j["uses"].split("@")[1] for f in sorted(callers.glob("*.yml"))
                          for j in yaml.safe_load(f.read_text())["jobs"].values()], [compat["ci_platform_sha"]])


BESZEL_SECRET = "{{{{ edge_secrets['beszel_{}_' ~ inventory_hostname | replace('-', '_')] | default('') }}}}".format
BESZEL_PUSH = {"beszel_agent_token": BESZEL_SECRET("token"), "beszel_agent_fingerprint": BESZEL_SECRET("fingerprint")}
BESZEL_PULL = {"beszel_agent_listen_address": "{{ ansible_facts['tailscale0']['ipv4']['address'] | default('') }}"}
# Per play: the inputs it passes the platform's beszel_agent (the mode is the instance's beszel_systems entry) and the
# role it runs after (the app and agent VMs' docker group must exist; None: no role before it).
BESZEL = {
    "playbooks/proxmox-host.yml": ({**BESZEL_PUSH, "beszel_agent_hub_address": "{{ pve_host_heartbeat.edge_ip | default('') }}"}, "pve_host"),
    "playbooks/db.yml": ({**BESZEL_PUSH, "beszel_agent_hub_address": "{{ db_heartbeat_edge_ip }}"}, "db_host"),
    "playbooks/app.yml": (BESZEL_PUSH, "docker"),
    "playbooks/llm.yml": (BESZEL_PULL, "llm_host"),
    "playbooks/memory.yml": (BESZEL_PULL, "docker"),
    "playbooks/service-vm.yml": (BESZEL_PULL, "docker"),
    "playbooks/print.yml": (BESZEL_PULL, "print_host"),
    "playbooks/backup.yml": ({**BESZEL_PUSH, "beszel_agent_hub_address": "{{ backup_hub_edge_ip }}"}, None),
}


def play_roles(path):
    """The roles of a playbook's plays in the order Ansible runs them: (name, the entry that names it)."""
    out = []
    for play in yaml.safe_load((ROOT / path).read_text()):
        for k in ("pre_tasks", "roles", "tasks", "post_tasks"):
            for e in walk(play.get(k) or []) if k != "roles" else play.get(k) or []:
                if k == "roles":
                    out.append((e if isinstance(e, str) else e["role"], e))
                for mod in ("ansible.builtin.import_role", "ansible.builtin.include_role"):
                    if isinstance(e, dict) and mod in e:
                        out.append((e[mod]["name"], e))
    return out


class BeszelAgent(unittest.TestCase):
    def test_each_play_runs_the_agent_once_after_its_prerequisite_with_its_modes_inputs(self):
        for path, (inputs, after) in BESZEL.items():
            roles = play_roles(path)
            names = [n for n, _ in roles]
            with self.subTest(play=path):
                self.assertEqual(names.count("beszel_agent"), 1)
                if after is not None:
                    self.assertLess(names.index(after), names.index("beszel_agent"))
                entry = roles[names.index("beszel_agent")][1]
                self.assertEqual(entry.get("vars"), inputs)
                self.assertNotIn("beszel_agent_mode", entry.get("vars") or {})
                # A push play passes its system's token and fingerprint: nothing of the role logs them.
                self.assertIs(entry.get("no_log", False), "beszel_agent_token" in inputs)

    def test_the_backup_play_runs_secrets_load_and_the_agent_only(self):
        """No tailnet_host or guest role on the backup VM: nothing of its Tailscale, logins, sshd or packages changes."""
        self.assertEqual([n for n, _ in play_roles("playbooks/backup.yml")], ["secrets_load", "beszel_agent"])
        play = yaml.safe_load((ROOT / "playbooks/backup.yml").read_text())[1]
        self.assertEqual(play["hosts"], "backups")

    def test_update_reaches_the_backups_group(self):
        play = yaml.safe_load((ROOT / "playbooks/guest-update.yml").read_text())[1]
        self.assertIn("backups", play["hosts"].split(":"))

    def test_no_other_play_runs_the_agent(self):
        for path in set(HOME_FILES) - set(BESZEL):
            with self.subTest(play=path):
                self.assertNotIn("beszel_agent", [n for n, _ in play_roles(path)])

    def test_the_platform_role_adds_no_task_that_runs_for_real_in_check_mode(self):
        """Rule 7: beszel_agent's own tasks honour --check; it adds no probe to PROBES."""
        files = sorted((PLATFORM / "roles/beszel_agent").rglob("*.y*ml"))
        self.assertTrue(files)
        for f in files:
            with self.subTest(file=str(f.relative_to(PLATFORM))):
                self.assertNotRegex(f.read_text(), r"\bcheck_mode\s*:")
                tasks = (yaml.safe_load(f.read_text()) or []) if f.parent.name in ("tasks", "handlers") else []
                self.assertEqual([t.get("name") for t in walk(tasks) if set(t) & MODULE_KEYS], [])


class PrintHost(unittest.TestCase):
    """CUPS answers the tailnet only, and the printers are the owner's data: a converge never touches a queue."""

    def conf(self):
        text = (ROOT / "roles/print_host/templates/cupsd.conf.j2").read_text()
        return jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(text).render(
            _print_ip={"stdout": "100.64.0.9\n"}, inventory_hostname="print", magicdns_base_domain="ts.example.com",
            tailnet_v4_prefix="100.64.0.0/10",
            **yaml.safe_load((ROOT / "roles/print_host/defaults/main.yml").read_text())).splitlines()

    def test_cups_listens_on_the_tailnet_address_and_answers_the_tailnet_alone(self):
        conf = self.conf()
        self.assertEqual([x for x in conf if re.match(r"(Listen|Port|SSLListen|SSLPort)\b", x)],
                         ["Listen 100.64.0.9:631", "Listen /run/cups/cups.sock"])
        location = conf[conf.index("<Location />"):conf.index("</Location>")]
        self.assertEqual([x.strip() for x in location[1:]], ["Order allow,deny", "Allow from 100.64.0.0/10"])
        self.assertIn("ServerAlias print print.ts.example.com", conf)
        self.assertIn("WebInterface No", conf)

    def test_a_job_waits_for_its_printer_and_its_document_is_not_kept(self):
        conf = self.conf()
        self.assertIn("ErrorPolicy retry-current-job", conf)
        self.assertIn("PreserveJobFiles No", conf)

    def test_administration_needs_a_login(self):
        text = "\n".join(self.conf())
        for op in ("CUPS-Add-Modify-Printer", "CUPS-Delete-Printer", "Cancel-Jobs"):
            with self.subTest(op=op):
                (block,) = [b for b in re.findall(r"<Limit ([^>]+)>(.*?)</Limit>", text, re.S) if op in b[0].split()]
                self.assertIn("AuthType Default", block[1])
                self.assertIn("Require user @SYSTEM", block[1])

    def test_no_task_touches_a_queue(self):
        for f in sorted((ROOT / "roles/print_host").rglob("*.y*ml")):
            with self.subTest(file=f.name):
                # The agent's user is in that group; no task runs the command.
                self.assertNotRegex(f.read_text().replace("['lpadmin']", ""), r"lpadmin|printers\.conf|cupsctl")

    def test_the_agent_is_not_root_and_comes_only_with_a_token(self):
        tasks = {t["name"]: t for t in walk(yaml.safe_load((ROOT / "roles/print_host/tasks/main.yml").read_text()))}
        self.assertEqual(tasks["The queue page's agent"]["when"], "print_host_agent_token | length > 0")
        self.assertEqual(yaml.safe_load((ROOT / "roles/print_host/defaults/main.yml").read_text())["print_host_agent_token"], "")
        unit = (ROOT / "roles/print_host/templates/print-agent.service.j2").read_text().splitlines()
        for line in ("User=print-agent", "CapabilityBoundingSet=", "NoNewPrivileges=yes", "ProtectSystem=strict",
                     "Environment=PRINT_AGENT_LISTEN={{ _print_ip.stdout | trim }}"):
            self.assertIn(line, unit)
        self.assertNotIn("print_host_agent_token", "\n".join(unit))

    def test_nothing_that_discovers_printers_is_installed(self):
        tasks = {t["name"]: t for t in walk(yaml.safe_load((ROOT / "roles/print_host/tasks/main.yml").read_text()))}
        self.assertIs(tasks["CUPS and its filters, nothing that discovers printers"]["ansible.builtin.apt"]["install_recommends"], False)
        self.assertEqual(tasks["No printer discovery daemon"]["ansible.builtin.apt"]["state"], "absent")


HOME_INPUTS = "The inputs: the environment is production, or proxmox-<site> with a plain site and one host"
BACKUP_INPUTS = "The inputs: the environment is proxmox-<site> with a plain site and one host"
GUARD_STEP = "Not in the edge's push window"
# A stand-in for backup-quiet.py: records the schedule it was given and passes.
FAKE_QUIET = '#!/usr/bin/env python3\nimport os, sys\nopen(os.environ["QUIET_ARGS"], "w").write("\\n".join(sys.argv[1:]))\n'


SUMMARY_MD, RUN_SUMMARY = '"$RUNNER_TEMP/summary.md"', '"$GITHUB_STEP_SUMMARY"'
FIRST_SITES = {PLAY_WF: ("run", HOME_INPUTS), PLAN_WF: ("plan", SITE_STEP)}


class FirstJob(unittest.TestCase):
    """GitHub creates an environment a job names when that job starts: home-play and proxmox-plan check the inputs that
    name it in a job with no environment and no secret, which the job that has one needs."""

    def test_a_job_with_no_environment_and_no_secret_checks_the_inputs_and_the_main_job_needs_it(self):
        for name, (main, title) in FIRST_SITES.items():
            jobs = workflow(name)["jobs"]
            with self.subTest(name=name):
                self.assertEqual(list(jobs), ["inputs", main])
                self.assertEqual(jobs[main]["needs"], "inputs")
                self.assertNotIn("if", jobs[main], "a failed inputs job must skip it")
                first = jobs["inputs"]
                self.assertEqual(set(first), {"runs-on", "timeout-minutes", "defaults", "env", "steps"})
                self.assertNotIn("secrets.", yaml.safe_dump(first))
                self.assertEqual(first["env"]["PLATFORM_INSTANCE_DIR"], "${{ inputs.instance_path }}")  # from the workspace
                ref, checkout, check = first["steps"]
                self.assertEqual(ref["name"], REF_STEP)
                self.assertEqual((checkout["uses"], checkout["with"]), (CHECKOUT, TREES[0]))
                same = next(s for s in jobs[main]["steps"] if s.get("name") == title)
                self.assertEqual(check, same, "the main job checks again what it checked out itself")
                for k in ("ENVIRONMENT", "SITE", "HOST", "PLAY", "ADDRESS", "GROUP", "CODE_REPOSITORY", "CODE_REF"):
                    self.assertEqual(first["env"].get(k), jobs[main]["env"].get(k))

    def test_a_mistyped_site_or_environment_ends_the_run_in_it(self):
        guest = (("production", "", "db", 0), ("proxmox-example", "example", "vault", 0), ("proxmox-exmaple", "exmaple", "vault", 1),
                 ("proxmox-example", "exmaple", "vault", 1), ("prodution", "", "db", 1), ("proxmox-", "", "vault", 1))
        plan = (("", "example", "", 0), ("", "exmaple", "", 1), ("", "Example", "", 1), ("", "", "", 1), ("", "../example", "", 1))
        for name, cases in ((PLAY_WF, guest), (PLAN_WF, plan)):
            s = workflow(name)["jobs"]["inputs"]["steps"][-1]
            for env_, site, host, rc in cases:
                with self.subTest(name=name, env=env_, site=site), tempfile.TemporaryDirectory() as d:
                    Path(d, "inst/nodes").mkdir(parents=True)
                    Path(d, "inst/nodes/example.yml").write_text("site: example\n")
                    r = subprocess.run(argv(name, s, "inputs"), cwd=d, capture_output=True, text=True, check=False, env=child_env(
                        {"ENVIRONMENT": env_, "SITE": site, "HOST": host, "PLATFORM_INSTANCE_DIR": "inst", **play_env(PLAYS["guest"])}))
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                    self.assertEqual("nothing ran" in r.stdout, rc != 0)


class AllowedRefs(unittest.TestCase):
    """GitHub enforces no environment's branch rule on a private repository of a free plan: a workflow that reads a
    secret refuses the caller's ref itself, in a job with no environment and no secret that every other job needs."""

    MAIN = "refs/heads/main"
    # The instance's own guard refused these when it allowed main only, and these when it also allowed two prefixes.
    REFUSED = ("refs/heads/feature/x", "refs/heads/mainx", "refs/heads/main/x", "refs/tags/v1.0.0", "refs/pull/1/merge", "refs/heads/prepare",
               "refs/heads/prepare/", "refs/heads/cutover", "refs/heads/bump/x", "refs/heads/Main", "refs/heads/main ",
               " refs/heads/main", "refs/heads/main\nrefs/heads/x", "xrefs/heads/main", "main", "refs/heads/", "",
               "refs/heads/secrets")  # last: the secret scan reads that word followed by a string as a key
    PREFIXES = "refs/heads/main refs/heads/prepare/?* refs/heads/cutover/?*"
    LISTS = (  # (allowed_refs, the refs it admits, the refs it refuses)
        (PREFIXES, (MAIN, "refs/heads/prepare/a", "refs/heads/cutover/a-b/c"), REFUSED),
        (f"  refs/heads/release \t\n {MAIN}\n", (MAIN, "refs/heads/release"), REFUSED),
        ("refs/tags/v[0-9]*", ("refs/tags/v1.0.0", "refs/tags/v0"), (MAIN, "refs/tags/x1", "refs/tags/", "")),
        # only whitespace separates patterns: `|`, `,` and quotes are a pattern's own characters
        (f"{MAIN}|refs/heads/x", (f"{MAIN}|refs/heads/x",), (MAIN, "refs/heads/x")),
        (f"{MAIN},refs/heads/x", (f"{MAIN},refs/heads/x",), (MAIN, "refs/heads/x")),
        (f"'{MAIN}'", (f"'{MAIN}'",), (MAIN,)),
        (f'"{MAIN}"', (f'"{MAIN}"',), (MAIN,)),
        ("$REF", ("$REF",), (MAIN,)),
        ("$(echo refs/heads/main)", ("$(echo", "refs/heads/main)"), (MAIN,)),  # two patterns, and nothing is run
        ("*", (MAIN, "refs/pull/1/merge"), ("",)),  # an empty ref is refused whatever the list
        ("", (), (MAIN, "", "*")),
        (" \t\n", (), (MAIN, "")),
    )

    def guard(self, name):
        return workflow(name)["jobs"][REF_GUARDED[name]]["steps"][0]

    def run_guard(self, name, ref, allowed, cwd):
        return subprocess.run(argv(name, self.guard(name), REF_GUARDED[name]), cwd=cwd, capture_output=True, text=True, check=False,
                              env=child_env({"REF": ref, "ALLOWED_REFS": allowed}))

    def test_every_workflow_that_reads_a_secret_takes_allowed_refs_and_no_other_does(self):
        reads = [f.name for f in sorted(WF.glob("home-*.yml")) if re.search(r"secrets\.|secrets: inherit", f.read_text())]
        self.assertEqual(reads, sorted(REF_GUARDED))
        for f in sorted(WF.glob("home-*.yml")):
            doc = workflow(f.name)
            given = doc[True]["workflow_call"]["inputs"].get("allowed_refs")
            with self.subTest(name=f.name):
                if f.name not in REF_GUARDED:
                    self.assertIsNone(given)
                    self.assertNotIn("allowed_refs", f.read_text())
                    continue
                self.assertEqual({k: v for k, v in given.items() if k != "description"}, REF_INPUT)

    def test_the_check_is_the_first_step_of_a_job_with_no_environment_and_no_secret_that_every_other_job_needs(self):
        for name, first in REF_GUARDED.items():
            jobs = workflow(name)["jobs"]
            with self.subTest(name=name):
                self.assertEqual(list(jobs)[0], first)
                head = jobs[first]
                self.assertFalse({"needs", "if", "environment", "concurrency", "uses", "continue-on-error"} & set(head))
                self.assertNotIn("secrets.", yaml.safe_dump(head))
                self.assertEqual(head["defaults"], {"run": {"shell": "bash"}})
                if first == "ref":
                    self.assertEqual(head, {"runs-on": "ubuntu-24.04", "timeout-minutes": 5, "permissions": {}, "defaults": head["defaults"],
                                            "steps": [self.guard(name)]})
                self.assertEqual(self.guard(name), self.guard(PLAY_WF), "one check, the same in every workflow")
                # Read once; a workflow that calls another here hands the same list on in `with`.
                own = {k: {x: y for x, y in j.items() if x != "with"} for k, j in jobs.items()}
                self.assertEqual(yaml.safe_dump(own).count("inputs.allowed_refs"), 1)
                for k, j in jobs.items():
                    if k == first:
                        continue
                    needs = [j["needs"]] if isinstance(j.get("needs"), str) else j.get("needs", [])
                    self.assertIn(first, needs, f"{k} would start beside the check")
                    if re.search(r"always\(\)|cancelled\(\)|failure\(\)", str(j.get("if", ""))):  # it runs after a need that failed
                        self.assertIn(f"needs.{first}.result == 'success' &&", j["if"], k)
                        self.assertNotIn("||", j["if"].split(f"needs.{first}.result == 'success' &&")[0])
        s = self.guard(PLAY_WF)
        self.assertEqual({k: v for k, v in s.items() if k != "run"},
                         {"name": REF_STEP, "env": {"REF": "${{ github.ref }}", "ALLOWED_REFS": "${{ inputs.allowed_refs }}"}})
        self.assertNotIn("${{", s["run"])

    def test_the_default_admits_main_only_and_a_refusal_names_the_ref(self):
        with tempfile.TemporaryDirectory() as d:
            for name in REF_GUARDED:
                r = self.run_guard(name, self.MAIN, REF_INPUT["default"], d)
                self.assertEqual((r.returncode, r.stdout + r.stderr), (0, ""), name)
                for ref in self.REFUSED:
                    with self.subTest(name=name, ref=ref):
                        r = self.run_guard(name, ref, REF_INPUT["default"], d)
                        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                        self.assertTrue(r.stdout.startswith("::error::") and r.stdout.endswith("nothing ran.\n"), r.stdout)
                        self.assertIn(f"'{ref}'" if ref else "is empty", r.stdout)

    def test_a_list_admits_what_one_of_its_patterns_matches_and_an_empty_ref_or_list_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            for name in REF_GUARDED:
                for allowed, admitted, refused in self.LISTS:
                    for ref, rc in [(x, 0) for x in admitted] + [(x, 1) for x in refused]:
                        with self.subTest(name=name, allowed=allowed, ref=ref):
                            r = self.run_guard(name, ref, allowed, d)
                            self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                            self.assertEqual("nothing ran" in r.stdout, rc != 0)

    def test_a_pattern_is_matched_against_the_ref_and_never_against_the_runners_files(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "refs/heads").mkdir(parents=True)
            Path(d, "refs/heads/other").write_text("")
            for name in REF_GUARDED:
                with self.subTest(name=name):
                    self.assertEqual(self.run_guard(name, self.MAIN, "refs/heads/*", d).returncode, 0)
                    self.assertEqual(self.run_guard(name, "refs/heads/other", "refs/heads/m*", d).returncode, 1)
                    self.assertEqual(self.run_guard(name, "refs/tags/v1", "refs/heads/*", d).returncode, 1)


class HostGuards(unittest.TestCase):
    """proxmox-host and proxmox-upgrade, as plan and apply: the site files are checked before any secret, and what the
    hosts print reaches the log and the summary only through the log guard."""

    def test_the_site_files_are_checked_before_any_secret(self):
        for name in (PROXMOX, UPGRADE):
            steps = job(name)["steps"]
            with self.subTest(name=name):
                first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
                setup = next(i for i, s in enumerate(steps) if s.get("uses") == SETUP)
                (valid,) = runs(steps, SITES_CHECK)
                self.assertTrue(setup < valid < first_secret)
                self.assertEqual(steps[valid]["run"], SITES_CHECK)
                self.assertNotIn("if", steps[valid])

    def test_the_log_guard_runs_before_the_one_step_that_writes_the_summary(self):
        for name in (PROXMOX, UPGRADE):
            steps = job(name)["steps"]
            with self.subTest(name=name):
                (guard,) = [i for i, s in enumerate(steps) if s.get("id") == "guard"]
                g = steps[guard]
                self.assertEqual(g["if"], "always()")
                self.assertEqual(g["run"].splitlines()[:3], [
                    GUARD_TRAP, 'bash ../home/scripts/log-guard.sh "$RUNNER_TEMP/job.log" "$RUNNER_TEMP/guard.json"',
                    f'bash ../home/scripts/log-guard.sh {SUMMARY_MD} "$RUNNER_TEMP/guard.json"'])
                (summary,) = runs(steps, RUN_SUMMARY)
                self.assertEqual(summary, guard + 1)
                self.assertEqual(steps[summary], {"name": "Summary", "if": GUARD_IF, "run": f"cat {SUMMARY_MD} >> {RUN_SUMMARY}"})
                values = next(s for s in steps if "sops decrypt" in s.get("run", ""))
                self.assertLess(steps.index(values), runs(steps, "runner-tailnet.sh up")[0])
                self.assertEqual(values["run"], next(s for s in workflow(PLAN_WF)["jobs"]["plan"]["steps"]
                                                     if "sops decrypt" in s.get("run", ""))["run"] + f": > {SUMMARY_MD}\n")
                # Every step that runs a play or a command on a host, but the fingerprint's save and compare as in apply.
                reached = [i for i, s in enumerate(steps) if re.search(r"\bssh(_to)? |ansible-playbook ", s.get("run", ""))
                           and not re.search(r"bash -s (save|compare) < ", s["run"])]
                self.assertEqual(len(reached), 3 if name == PROXMOX else 2)
                for i in reached:
                    self.assertLess(i, guard)
                    self.assertIn('"$RUNNER_TEMP/job.log"', steps[i]["run"], steps[i]["name"])
                    self.assertNotIn("tee -a \"$GITHUB", steps[i]["run"])
                self.assertEqual(steps[-1], {"name": "Leave tailnet", "if": "always()", "run": "scripts/runner-tailnet.sh down"})
        check = next(s for s in job(PROXMOX)["steps"] if "root-only.sh" in s.get("run", ""))
        self.assertEqual((check["run"].splitlines()[0], check["run"].strip().splitlines()[-1]), ("{", "} " + JOB_LOG))
        self.assertTrue(play_step(PROXMOX)["run"].rstrip().endswith(JOB_LOG))

    def test_what_a_host_prints_is_held_for_the_guard(self):
        """The two steps of proxmox-host that a fake ssh or ansible-playbook can stand in for, run whole."""
        run_step = Upgrade.run_step
        holds = next(s["name"] for s in job(PROXMOX)["steps"] if "pveversion" in s.get("run", ""))
        r, calls, d = run_step(self, holds, {"SSH_SAYS": "said-by-a-host"}, name=PROXMOX)
        self.assertEqual((r.returncode, r.stdout + r.stderr, len(calls)), (0, "", 8))
        self.assertEqual((d / "tmp/summary.md").read_text().count("said-by-a-host"), 8)
        play = play_step(PROXMOX)["name"]
        with tempfile.TemporaryDirectory() as b:
            Path(b, "ansible-playbook").write_text("#!/bin/sh\necho said-by-the-play\necho its-stderr >&2\nexit 2\n")
            Path(b, "ansible-playbook").chmod(0o755)
            r, _, d = run_step(self, play, {"PATH": f"{b}:{caller_path()}", "MODE": "check", "TAGS": "", "SITE": "example",
                                            "ROTATE": "false"}, name=PROXMOX)
        self.assertEqual((r.returncode, r.stdout + r.stderr), (2, ""))
        self.assertEqual((d / "tmp/job.log").read_text(), "said-by-the-play\nits-stderr\n")

    def test_a_decrypted_value_in_the_log_or_the_summary_withholds_both(self):
        secret = "tskey-auth-kExampleCNTRL-Fake0123456789abcdef"
        for name in (PROXMOX, UPGRADE):
            g = next(s for s in job(name)["steps"] if s.get("id") == "guard")
            for log, summary, rc in (("clean log\n", "clean summary\n", 0), (f"key {secret}\n", "clean summary\n", 1),
                                     ("clean log\n", f"key {secret}\n", 1)):
                with self.subTest(name=name, log=log, summary=summary), tempfile.TemporaryDirectory() as d:
                    for sub in ("platform", "home", "tmp"):
                        Path(d, sub).mkdir()
                    Path(d, "home/scripts").symlink_to(ROOT / "scripts")
                    Path(d, "tmp/job.log").write_text(log)
                    Path(d, "tmp/summary.md").write_text(summary)
                    Path(d, "tmp/guard.json").write_text(json.dumps({"tailscale_authkey": secret}))
                    r = subprocess.run(argv(name, g), cwd=Path(d, "platform"), capture_output=True, text=True, check=False,
                                       env=child_env({"RUNNER_TEMP": str(Path(d, "tmp"))}))
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                    self.assertEqual("clean log" in r.stdout, rc == 0)
                    self.assertNotIn(secret, r.stdout + r.stderr)
                    self.assertFalse(Path(d, "tmp/guard.json").exists())


class BackupHost(unittest.TestCase):
    """home-backup-host: converge and update refuse to start in the edge's push window; its play reads the site's
    heartbeat file only."""

    def workspace(self, schedule):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        shutil.copytree(ROOT / "examples/instance-home", d / "inst")
        hosts_file = d / "inst/inventory/hosts.yml"
        hosts = yaml.safe_load(hosts_file.read_text())
        hosts["all"]["children"]["backups"] = {"hosts": {"backup": {"tailnet_host_tag": "tag:backup"}}}
        hosts_file.write_text(yaml.safe_dump(hosts, sort_keys=False))
        main = d / "inst/inventory/group_vars/all/main.yml"
        text = re.sub(r"(?m)^backup_schedule:.*\n", "", main.read_text())
        main.write_text(text + (f"backup_schedule: {json.dumps(schedule)}\n" if schedule is not None else ""))
        (d / "platform").mkdir()
        return d

    def test_the_guard_runs_before_the_play_and_not_for_check(self):
        steps = job(BACKUP_WF)["steps"]
        titles = [s.get("name") for s in steps]
        guard = step(BACKUP_WF, GUARD_STEP)
        play = next(i for i, t in enumerate(titles) if (t or "").startswith("Check, converge or update"))
        self.assertLess(titles.index(GUARD_STEP), play)
        self.assertLess(titles.index(GUEST_MODE_STEP), titles.index(GUARD_STEP))
        first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
        self.assertLess(titles.index(GUARD_STEP), first_secret)
        self.assertEqual(guard["if"], "inputs.mode != 'check'")
        self.assertIn('python3 ../home/scripts/backup-quiet.py "$SCHEDULE"', guard["run"])
        self.assertIn('ansible-inventory -i "$PLATFORM_INSTANCE_DIR/inventory/hosts.yml" --host "$HOST"', guard["run"])

    def test_the_guard_passes_the_hosts_schedule_and_fails_closed(self):
        guard = step(BACKUP_WF, GUARD_STEP)
        for schedule in ("*-*-* 00,12:00:00 UTC", "*-*-* 03:30:00 UTC"):
            with self.subTest(schedule=schedule):
                d = self.workspace(schedule)
                (d / "home/scripts").mkdir(parents=True)
                (d / "home/scripts/backup-quiet.py").write_text(FAKE_QUIET)
                r = subprocess.run(argv(BACKUP_WF, guard), cwd=d / "platform", capture_output=True, text=True, check=False,
                                   env=child_env({"PLATFORM_INSTANCE_DIR": "../inst", "HOST": "backup",
                                                  "QUIET_ARGS": str(d / "args")}))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((d / "args").read_text(), schedule)
        every_hour = "*-*-* " + ",".join(str(h) for h in range(24)) + ":00:00 UTC"
        for schedule, why in ((None, "backup_schedule"), ("", "backup_schedule"), ("daily", "backup-quiet:"),
                              (every_hour, "push window")):
            with self.subTest(schedule=schedule):
                d = self.workspace(schedule)
                (d / "home").symlink_to(ROOT)
                r = subprocess.run(argv(BACKUP_WF, guard), cwd=d / "platform", capture_output=True, text=True, check=False,
                                   env=child_env({"PLATFORM_INSTANCE_DIR": "../inst", "HOST": "backup"}))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(why, r.stdout + r.stderr)

    def test_production_is_refused_before_any_secret(self):
        steps = job(BACKUP_WF)["steps"]
        titles = [s.get("name") for s in steps]
        first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
        self.assertLess(titles.index(BACKUP_INPUTS), first_secret)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "inst/nodes").mkdir(parents=True)
            Path(d, "inst/nodes/example.yml").write_text("site: example\n")
            for env_, site, rc in (("production", "", 1), ("production", "example", 1), ("proxmox-example", "example", 0)):
                with self.subTest(env=env_, site=site):
                    r = subprocess.run(argv(BACKUP_WF, step(BACKUP_WF, BACKUP_INPUTS)), cwd=d, capture_output=True, text=True,
                                       env=child_env({"ENVIRONMENT": env_, "SITE": site, "HOST": "backup",
                                                      "PLATFORM_INSTANCE_DIR": str(Path(d, "inst"))}), check=False)
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                    if rc:
                        self.assertIn("backup-host runs only from proxmox-<site>", r.stdout)

    def test_the_play_reads_the_sites_heartbeat_file_only(self):
        s = play_step(BACKUP_WF)
        self.assertNotIn("deploy_authorized_key", s["run"])
        self.assertNotIn("guests/", s["run"])
        for mode in ("converge", "update"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                bin_dir = Path(d, "bin")
                bin_dir.mkdir()
                fake = bin_dir / "ansible-playbook"
                fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                fake.chmod(0o755)
                shutil.copytree(ROOT / "examples/instance-home", Path(d, "inst"))
                env = {"MODE": mode, "HOST": "backup", "ENVIRONMENT": "proxmox-example", "SITE": "example", "GUEST_IP": "100.64.0.9",
                       "PLATFORM_INSTANCE_DIR": str(Path(d, "inst")), "RUNNER_TEMP": d, "ARGS_FILE": str(Path(d, "args")),
                       "PATH": f"{bin_dir}:{caller_path()}"}
                r = subprocess.run(argv(BACKUP_WF, s), cwd=d, env=child_env(env), capture_output=True, text=True, check=False)
                self.assertEqual(r.returncode, 0, r.stderr)
                args = Path(d, "args").read_text().splitlines()
                (node_vars,) = [a[1:] for a in args if a.startswith("@") and a.endswith("node-vars.json")]
                self.assertEqual(json.loads(Path(node_vars).read_text()),
                                 {"secrets_load_files": ["nodes/example/heartbeat.sops.yaml"]})
                self.assertEqual(args[0], "../home/playbooks/" + ("backup.yml" if mode == "converge" else "guest-update.yml"))
                self.assertEqual(args[args.index("--limit") + 1], "backup")


class SharedRoles(unittest.TestCase):
    def test_every_role_the_home_side_uses_is_its_own_or_the_platforms(self):
        # The platform's instance-paths-test.py asserts the home roles are absent from it.
        self.assertEqual({p.name for p in (ROOT / "roles").iterdir()}, HOME_ROLES)
        roles = HOME_ROLES | {p.name for p in (PLATFORM / "roles").iterdir()}
        files = [ROOT / f for f in HOME_FILES] + [p for r in HOME_ROLES for p in (ROOT / "roles" / r).rglob("*.y*ml")]
        used = set()
        for f in files:
            used |= set(re.findall(r"^\s*(?:-\s+)?name:\s*(\w+)\s*$", f.read_text(), re.M)) & roles
            used |= set(re.findall(r"^\s+-\s+(\w+)\s*$", f.read_text(), re.M)) & roles
        self.assertTrue({"tailnet_host", "docker", "secrets_load"} <= used, used)
        for role in used - HOME_ROLES:
            with self.subTest(role=role):
                self.assertTrue((PLATFORM / "roles" / role / "tasks").is_dir())


class OwnCI(unittest.TestCase):
    """This repository's ci.yml: only a pull request's superseded run is cancelled; another commit never cancels a run on main."""

    def test_only_a_pull_requests_previous_run_is_cancelled(self):
        self.assertEqual(workflow("ci.yml")["concurrency"], CI_CONCURRENCY)

    def test_every_test_script_is_run_by_ci(self):
        """A suite nothing runs guards nothing. NOT_RUN_BY_CI names each exception with its reason; none today."""
        jobs = workflow("ci.yml")["jobs"]
        runs = {name: "\n".join(s.get("run", "") for s in j.get("steps", [])) for name, j in jobs.items()}
        suites = sorted(p.relative_to(ROOT).as_posix() for d in ("scripts", "tests") for p in (ROOT / d).rglob("*-test.*"))
        self.assertGreater(len(suites), 20)
        for suite in suites:
            with self.subTest(suite=suite):
                # terraform's job runs in home/terraform and names its two suites ../scripts/<name>
                named = [j for j, text in runs.items() if re.search(rf"(?:home|\.\.)/{re.escape(suite)}(?!\S)", text)]
                self.assertEqual(bool(named), suite not in NOT_RUN_BY_CI, named)
                self.assertNotIn("lint", named)
        self.assertLessEqual(set(NOT_RUN_BY_CI), set(suites))

    def test_the_platform_commit_is_read_once_and_every_platform_checkout_is_at_it(self):
        """Rule 3: CI runs the platform at compat.yml's ci_platform_sha only, read and checked in one job."""
        jobs = workflow("ci.yml")["jobs"]
        self.assertEqual((WF / "ci.yml").read_text().count("ci_platform_sha:/"), 1)
        self.assertEqual(jobs["pin"]["outputs"], {"sha": "${{ steps.pin.outputs.sha }}"})
        (read,) = [s for s in jobs["pin"]["steps"] if s.get("id") == "pin"]
        lines = [line.strip() for line in read["run"].splitlines()]
        self.assertEqual(lines[:2], ["sha=\"$(awk '/^ci_platform_sha:/{print $2}' home/compat.yml)\"", 'sha="${CALLED_WITH:-$sha}"'])
        self.assertTrue(lines[2].startswith('[[ "$sha" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] ||'), lines[2])
        self.assertEqual(read["env"], {"CALLED_WITH": "${{ inputs.platform_sha }}"})  # empty unless platform-drift.yml calls
        at = {"repository": "${{ env.PLATFORM_REPOSITORY }}", "ref": "${{ needs.pin.outputs.sha }}", "path": "platform",
              "persist-credentials": False}
        checkouts = [(name, s["with"]) for name, j in jobs.items() for s in j.get("steps", [])
                     if s.get("with", {}).get("path") == "platform"]
        self.assertEqual(sorted(n for n, _ in checkouts), ["caddy", "ci-gate", "history-scan", "lint", "platform-home-on", "unit", "verdict"])
        for name, with_ in checkouts:
            with self.subTest(job=name):
                # The gate runs whatever pin did: with no commit its checkout fails, never the platform's default branch.
                ref = "${{ needs.pin.outputs.sha || 'unresolved-platform-commit' }}" if name == "ci-gate" else at["ref"]
                self.assertEqual(with_, {**at, "ref": ref})
                self.assertIn("pin", jobs[name]["needs"])

    def test_a_pull_request_runs_every_job_and_only_platform_drift_runs_another_platform(self):
        """Rule 3 holds for every run a pull request, a push or a dispatch starts: `inputs.platform_sha` is empty there,
        so the pin is compat.yml's and nothing is skipped. Only workflow_call, which platform-drift.yml alone uses, sets it."""
        doc = workflow("ci.yml")
        self.assertEqual(doc[True], {"pull_request": None, "push": {"branches": ["main"]}, "workflow_dispatch": None, "workflow_call": {
            "inputs": {"platform_sha": {"description": "The platform commit to run against (full SHA)", "type": "string", "required": True}}}})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertEqual((WF / "ci.yml").read_text().count("inputs."), 9)
        conditional = {name: j["if"] for name, j in doc["jobs"].items() if "if" in j}
        self.assertEqual(conditional, {**{name: RUN for name in LIGHT}, **{name: FULL for name in HEAVY}, **{name: OWN_FULL for name in OWN},
                                       "ci-gate": "always()"})
        steps = {(name, s.get("name") or s.get("id") or s["uses"].split("@")[0]): s["if"]
                 for name, j in doc["jobs"].items() for s in j.get("steps", []) if "if" in s}
        self.assertEqual(steps, {("unit", "ci_platform's tag names ci_platform_sha"): NOT_DRIFT, ("unit", SHARED_STEP): NOT_DRIFT,
                                 ("ci-gate", "name"): RECORD, ("ci-gate", "actions/upload-artifact"): RECORD})
        callers = [f.name for f in sorted(WF.glob("*.yml")) for j in workflow(f.name)["jobs"].values()
                   if j.get("uses") == "./.github/workflows/ci.yml"]
        self.assertEqual(callers, [DRIFT_WF])

    def test_terraform_is_the_pinned_one_whatever_the_cache_restored(self):
        steps = workflow("ci.yml")["jobs"]["terraform"]["steps"]
        (cache,) = [s for s in steps if s.get("uses", "").startswith("actions/cache@")]
        self.assertRegex(cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        self.assertEqual(cache["with"], {
            "path": "${{ runner.temp }}/terraform.zip\n${{ runner.temp }}/tf-plugins\n",
            "key": "terraform-${{ steps.tf.outputs.version }}-${{ hashFiles('home/terraform/.terraform.lock.hcl') }}"})
        install = steps[steps.index(cache) + 1]
        self.assertEqual(install["env"], {"VERSION": "${{ steps.tf.outputs.version }}", "SHA": "${{ steps.tf.outputs.sha }}"})
        lines = [line.strip() for line in install["run"].splitlines()]
        check = 'echo "$SHA  $zip" | sha256sum -c -'  # not behind ||: a zip that is not the pinned one stops the job
        self.assertLess(next(i for i, line in enumerate(lines) if "curl" in line), lines.index(check))
        self.assertLess(lines.index(check), next(i for i, line in enumerate(lines) if line.startswith("unzip")))
        self.assertIn('echo "TF_PLUGIN_CACHE_DIR=$RUNNER_TEMP/tf-plugins" >> "$GITHUB_ENV"', lines)
        self.assertIn("terraform init -backend=false -input=false", [s.get("run") for s in steps[steps.index(install):]])

    def test_pins_and_the_module_name_one_terraform_version(self):
        """pve_host and CI install pins.yml's terraform_version; terraform/versions.tf refuses any other."""
        pin = yaml.safe_load((ROOT / "playbooks/group_vars/all/pins.yml").read_text())["terraform_version"]
        required = re.findall(r'^\s*required_version\s*=\s*"([^"]*)"', (ROOT / "terraform/versions.tf").read_text(), re.M)
        self.assertRegex(pin, r"^\d+\.\d+\.\d+$")
        self.assertEqual(required, [pin])

    def test_the_lint_job_runs_lint_sh_and_nothing_else_lints(self):
        """One list of linters, scripts/lint.sh, for CI and for a workstation: a linter named in ci.yml could drift from it."""
        ci = (WF / "ci.yml").read_text()
        steps = workflow("ci.yml")["jobs"]["lint"]["steps"]
        self.assertEqual(steps[-1]["run"], "home/scripts/lint.sh")
        for linter in ("yamllint -s", "collections ansible-lint", "--syntax-check", "shellcheck scripts", "lint-workflows.sh"):
            with self.subTest(linter=linter):
                self.assertNotIn(linter, ci)
                self.assertIn(linter, (ROOT / "scripts/lint.sh").read_text())

    def test_ci_installs_the_platforms_dev_set_and_a_home_workflow_its_deploy_set_both_with_hashes(self):
        """The platform's requirements.txt is what a deploy runs; its linters and test packages are in requirements-dev.txt."""
        jobs = workflow("ci.yml")["jobs"]
        dev = "pip install --require-hashes -r platform/requirements-dev.txt"
        self.assertEqual([name for name, j in jobs.items() if dev in [s.get("run") for s in j.get("steps", [])]], ["lint", "unit"])
        setups = {name: s.get("with") for name, j in jobs.items() for s in j.get("steps", []) if s.get("uses") == SETUP}
        self.assertEqual(setups, {"platform-home-on": {"requirements": "dev"}, "caddy": {"requirements": "dev"}})
        for f in sorted(WF.glob("*.yml")):
            for name, j in workflow(f.name)["jobs"].items():
                for s in j.get("steps", []):
                    with self.subTest(workflow=f.name, job=name):
                        if f.name.startswith("home-") and s.get("uses") == SETUP:
                            self.assertNotIn("requirements", s.get("with", {}))  # the action's default, deploy
                        for line in s.get("run", "").splitlines():
                            if "pip install" in line and "home/requirements.txt" not in line:
                                self.assertIn("pip install --require-hashes -r ", line)
        bump = [s.get("run") for s in workflow("home-bump-proxmox.yml")["jobs"]["bump"]["steps"]]
        self.assertIn("pip install --require-hashes -r requirements.txt", bump)

    def test_caddy_is_built_with_the_pins_the_platforms_one_reader_prints(self):
        """scripts/pin.sh in the platform checkout is the one shell reader of its versions.yml: no workflow here parses the file."""
        doc = workflow("ci.yml")
        (build,) = [s for s in doc["jobs"]["caddy"]["steps"] if "docker build" in s.get("run", "")]
        pins = yaml.safe_load((PLATFORM / "versions.yml").read_text())
        keys = sorted(k for k in pins if k.startswith("caddy_"))
        with tempfile.TemporaryDirectory() as d:
            Path(d, "docker").write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$FAKE_LOG"\n')
            Path(d, "docker").chmod(0o755)
            subprocess.run(github_shell(doc, doc["jobs"]["caddy"], build), cwd=PLATFORM, check=True,
                           env=child_env({"PATH": f"{d}:{caller_path()}", "FAKE_LOG": str(Path(d, "log"))}))
            args = Path(d, "log").read_text().splitlines()
        self.assertEqual(args[0], "build")
        self.assertEqual(sorted(a for flag, a in zip(args, args[1:]) if flag == "--build-arg"), [f"{k.upper()}={pins[k]}" for k in keys])
        self.assertEqual(args[-3:], ["-t", "edge-caddy:ci", "roles/stack/files/caddy"])
        for f in sorted(WF.glob("*.yml")):
            for line in f.read_text().splitlines():
                if "versions.yml" in line:
                    with self.subTest(workflow=f.name, line=line.strip()):  # the file as Ansible's variables, never parsed in a shell
                        self.assertRegex(line, r"-e @playbooks/group_vars/all/versions\.yml\b")

    def test_no_suite_leaves_bytecode_for_the_root_access_check(self):
        unit = workflow("ci.yml")["jobs"]["unit"]
        self.assertEqual(unit["env"]["PYTHONDONTWRITEBYTECODE"], "1")
        names = subprocess.run([sys.executable, str(PLATFORM / "scripts/child_env.py"), "--names"], env=child_env(), capture_output=True,
                               text=True, check=True).stdout.split()
        self.assertIn("PYTHONDONTWRITEBYTECODE", names)  # the platform's allow-list hands it on to each suite's children
        self.assertNotIn("__pycache__", (WF / "ci.yml").read_text())

    def test_every_job_but_pin_and_the_gate_runs_only_when_verdict_says_so_for_its_group(self):
        """A job with no such condition would run on a tree verdict skipped, and one that needs no verdict cannot read it."""
        jobs = workflow("ci.yml")["jobs"]
        self.assertEqual(sorted(jobs), sorted({"pin", "verdict", "ci-gate", *LIGHT, *HEAVY, *OWN}))
        for name, group in ((n, g) for g, names in ((RUN, LIGHT), (FULL, HEAVY), (OWN_FULL, OWN)) for n in names):
            with self.subTest(job=name):
                self.assertEqual(jobs[name]["if"], group)
                self.assertIn("verdict", [jobs[name]["needs"]] if isinstance(jobs[name]["needs"], str) else jobs[name]["needs"])
        self.assertFalse({"needs", "if"} & set(jobs["pin"]))

    def test_the_gate_waits_for_every_other_job_and_judges_each_in_its_group(self):
        """A job the gate does not need could fail, or be skipped by a failed job it needs, under a green gate."""
        jobs = workflow("ci.yml")["jobs"]
        gate = jobs.pop("ci-gate")
        self.assertEqual((gate["name"], gate["if"]), ("CI Gate", "always()"))
        self.assertEqual(sorted(gate["needs"]), sorted(jobs))
        echo, home, platform, decide = gate["steps"][:4]
        for name in jobs:
            self.assertIn(f"${{{{ needs.{name}.result }}}}", echo["run"])
        self.assertEqual(home, {"uses": CHECKOUT, "with": {"path": "home", "persist-credentials": False}})
        self.assertEqual(platform["uses"], CHECKOUT)
        results = {group: " ".join(f"${{{{ needs.{name}.result }}}}" for name in names)
                   for group, names in (("LIGHT", LIGHT), ("HEAVY", HEAVY), ("OWN", OWN))}
        self.assertEqual(decide["env"], {"PIN": "${{ needs.pin.result }}", "VERDICT": "${{ needs.verdict.result }}",
                                         "RUN": "${{ needs.verdict.outputs.run }}", "FULL": "${{ needs.verdict.outputs.full }}",
                                         "OWN_FULL": "${{ inputs.platform_sha && 'false' || needs.verdict.outputs.full }}", **results})
        self.assertEqual([line for line in decide["run"].splitlines() if not line.startswith("#")],
                         [f'"$GITHUB_WORKSPACE/platform/scripts/ci-verdict.sh" gate "${answer}" "$PIN" "$VERDICT" ${group}'
                          for answer, group in (("RUN", "LIGHT"), ("FULL", "HEAVY"), ("OWN_FULL", "OWN"))])
        for step in gate["steps"][:4]:  # none is skipped, whatever came before
            self.assertNotIn("if", step)

    def test_only_a_run_that_ran_every_job_at_ci_platform_records_its_tree(self):
        """The record lets a later push run nothing: a run that skipped a job writes none, nor does one at another platform."""
        jobs = workflow("ci.yml")["jobs"]
        name, upload = jobs["ci-gate"]["steps"][4:]
        self.assertEqual((name["id"], name["if"], upload["if"]), ("name", RECORD, RECORD))
        self.assertEqual(name["env"], {"TREE": "${{ needs.verdict.outputs.tree }}"})
        self.assertEqual(name["run"].splitlines(), ['test "$TREE" = "$(git rev-parse \'HEAD^{tree}\')"',
                                                    'echo "name=$("$GITHUB_WORKSPACE/platform/scripts/ci-verdict.sh" name "$TREE")" >> "$GITHUB_OUTPUT"',
                                                    'echo "$TREE" > "$RUNNER_TEMP/tree"'])
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[0-9a-f]{40}$")
        self.assertEqual(upload["with"], {"name": "${{ steps.name.outputs.name }}", "path": "${{ runner.temp }}/tree", "retention-days": 30,
                                          "overwrite": True, "if-no-files-found": "error"})
        uploads = [j for j in jobs for s in jobs[j].get("steps", []) if "upload-artifact" in str(s.get("uses", ""))]
        self.assertEqual(uploads, ["ci-gate"])

    def test_release_runs_the_platforms_guard_at_the_ci_platform_commit(self):
        """No copy of the guard here (rule 2): the platform's, from a checkout at compat.yml's ci_platform_sha."""
        steps = workflow("release.yml")["jobs"]["release"]["steps"]
        runs = "\n".join(s.get("run", "") for s in steps)
        self.assertIn("awk '/^ci_platform_sha:/{print $2}' compat.yml", runs)
        (platform,) = [s for s in steps if s.get("with", {}).get("path") == "platform"]
        self.assertEqual(platform["with"], {"repository": "${{ env.PLATFORM_REPOSITORY }}", "ref": "${{ steps.pin.outputs.sha }}",
                                            "path": "platform", "persist-credentials": False})
        (guard,) = [s for s in steps if s.get("id") == "guard"]
        self.assertEqual(guard["run"], 'platform/scripts/release-guard.sh >> "$GITHUB_OUTPUT"')  # its sha= and version= lines
        (publish,) = [s for s in steps if "releases" in s.get("run", "")]
        self.assertEqual(publish["env"], {"VERSION": "${{ steps.guard.outputs.version }}", "SHA": "${{ steps.guard.outputs.sha }}",
                                          "GH_TOKEN": "${{ github.token }}"})
        self.assertIn('target_commitish="$SHA"', publish["run"])
        self.assertNotIn("check-runs", runs)  # the gate is read by the guard, nowhere else
        self.assertLess(steps.index(platform), next(i for i, s in enumerate(steps) if "releases" in s.get("run", "")))

    def test_a_release_takes_a_version_or_a_bump_and_its_notes_are_the_platforms(self):
        """Rule 2 again: the guard chooses the version (typed, or the newest tag raised by bump) and release-notes.sh
        writes the notes, both the platform's at ci_platform_sha; every later step reads the guard's version."""
        doc = workflow("release.yml")
        self.assertEqual({k: {x: y for x, y in v.items() if x != "description"} for k, v in doc[True]["workflow_dispatch"]["inputs"].items()},
                         {"version": {"type": "string", "default": ""},
                          "bump": {"type": "choice", "options": ["patch", "minor"], "default": "patch"}})
        self.assertEqual(doc["permissions"], {"contents": "write", "checks": "read", "pull-requests": "read"})
        steps = doc["jobs"]["release"]["steps"]
        (guard,) = [s for s in steps if s.get("id") == "guard"]
        self.assertEqual(guard["env"], {"VERSION": "${{ inputs.version }}", "BUMP": "${{ inputs.bump }}", "GH_TOKEN": "${{ github.token }}"})
        text = (WF / "release.yml").read_text()
        self.assertEqual((text.count("inputs.version"), text.count("inputs.bump")), (1, 1), "only the guard reads what was typed")
        (publish,) = [s for s in steps if "releases" in s.get("run", "")]
        self.assertEqual(publish["run"].splitlines()[0], 'platform/scripts/release-notes.sh > "$RUNNER_TEMP/notes.md"')
        self.assertIn('-F body=@"$RUNNER_TEMP/notes.md"', publish["run"])
        self.assertNotIn("generate_release_notes", text)
        for script in ("release-guard.sh", "release-notes.sh"):  # at the commit CI runs, what this workflow checks out
            self.assertTrue((PLATFORM / "scripts" / script).stat().st_mode & 0o111, script)
        self.assertEqual(list((ROOT / "scripts").glob("release-*")), [], "a copy of the platform's script")
        guard_text = (PLATFORM / "scripts/release-guard.sh").read_text()
        self.assertIn("BUMP", guard_text)
        self.assertIn("printf 'sha=%s\\nversion=%s\\n'", guard_text)
        self.assertIn('"## Operator actions', (PLATFORM / "scripts/release-notes.sh").read_text().replace("'", '"'))

    def test_a_release_asks_the_instance_to_pin_it_and_passes_with_none_named(self):
        """Rule 1: the instance is named by a secret of the release environment, never in this tree. The job holding it
        runs after the release, with no permission of its own and no checkout."""
        doc = workflow("release.yml")
        pin = doc["jobs"]["pin"]
        self.assertEqual((pin["needs"], pin["environment"], pin["permissions"]), ("release", "release", {}))
        self.assertNotIn("secrets.", yaml.safe_dump(doc["jobs"]["release"]))
        (step,) = pin["steps"]
        self.assertEqual(doc["jobs"]["release"]["outputs"], {"version": "${{ steps.guard.outputs.version }}"})
        self.assertEqual(step["env"], {"VERSION": "${{ needs.release.outputs.version }}", "INSTANCE_REPOSITORY": "${{ secrets.INSTANCE_REPOSITORY }}",
                                       "GH_TOKEN": "${{ secrets.INSTANCE_DISPATCH_TOKEN }}"})
        self.assertNotIn("${{", step["run"])
        token, instance = "github_pat_DISPATCH_VALUE", "someone/their-instance"
        dispatch = ["api", "-X", "POST", f"repos/{instance}/actions/workflows/bump-proxmox.yml/dispatches",
                    "-f", "ref=main", "-f", "inputs[tag]=v1.2.3"]
        cases = (("no instance", "", token, "0", 0, [], "no instance was asked"),
                 ("neither", "", "", "0", 0, [], "no instance was asked"),
                 ("no token", instance, "", "0", 1, [], "INSTANCE_DISPATCH_TOKEN is not set"),
                 ("not a repository", "someone/their/instance", token, "0", 1, [], "is not owner/name"),
                 ("dispatched", instance, token, "0", 0, [dispatch], "Asked the instance's bump-proxmox workflow to pin v1.2.3."),
                 ("refused", instance, token, "1", 1, [dispatch], "could not be started"))
        for label, repo, tok, gh_rc, rc, calls, said in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                log = Path(d, "gh.log")
                log.write_text("")
                gh = Path(d, "gh")
                gh.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$FAKE_LOG"\n[ "$FAKE_RC" = 0 ] || echo "gh: HTTP 422" >&2\nexit "$FAKE_RC"\n')
                gh.chmod(0o755)
                r = subprocess.run(github_shell(doc, pin, step), cwd=d, capture_output=True, text=True, check=False,
                                   env=child_env({"PATH": f"{d}:{caller_path()}", "FAKE_LOG": str(log), "FAKE_RC": gh_rc, "VERSION": "1.2.3",
                                                  "INSTANCE_REPOSITORY": repo, "GH_TOKEN": tok}))
                out = r.stdout + r.stderr
                self.assertEqual(r.returncode, rc, out)
                self.assertIn(said, out)
                self.assertEqual("gh: HTTP 422" in r.stderr, label == "refused")  # gh's own reason reaches the log
                self.assertEqual(log.read_text().splitlines(), [" ".join(c) for c in calls])
                for hidden in (token, instance, "someone/their/instance"):  # the step itself prints neither; GitHub masks gh's words
                    self.assertNotIn(hidden, out)

    def test_every_job_that_runs_steps_has_a_timeout(self):
        """Without one a hung job holds a runner for GitHub's 360 minutes; a job that calls a workflow cannot carry one.
        home-play.yml's is its caller's, a number with a default."""
        for f in sorted(WF.glob("*.yml")):
            for name, j in workflow(f.name)["jobs"].items():
                if "uses" not in j:
                    with self.subTest(workflow=f.name, job=name):
                        if (f.name, name) == (PLAY_WF, "run"):
                            self.assertEqual(j.get("timeout-minutes"), "${{ inputs.timeout_minutes }}")
                            self.assertIsInstance(PLAY_INPUTS["timeout_minutes"][2], int)
                        else:
                            self.assertIsInstance(j.get("timeout-minutes"), int)


# GitHub's answers from FAKE_WORLD, each filtered by the call's --jq with the real jq, as gh does.
FAKE_VERDICT_GH = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(a[1] + "\n")
world, path = json.loads(os.environ["FAKE_WORLD"]), a[1]
if "/actions/artifacts?" in path:
    doc = {"artifacts": [x for x in world["artifacts"] if x["name"] == path.split("name=")[1].split("&")[0]]}
elif "/actions/workflows/ci.yml/runs?" in path:
    doc = {"workflow_runs": world["pushes"]}
elif "/actions/runs/" in path:
    doc = world["runs"][path.rsplit("/", 1)[1]]
elif path.endswith("/pulls"):
    doc = world["pulls"]
else:
    sys.exit(f"fake gh: unexpected call {a}")
sys.exit(subprocess.run(["jq", "-r", a[a.index("--jq") + 1]], input=json.dumps(doc), text=True).returncode)
"""


class Verdict(unittest.TestCase):
    """ci.yml's verdict and gate steps, as written, in a repository made here beside the platform checkout, against a fake gh:
    the script is the platform's (rule 2), the documentation set and the two guards for a platform-drift run are this file's."""
    REPO, PR_HEAD = "o/homelab-proxmox", "4" * 40
    ALL, DOCS_ONLY, NOTHING = ("run=true", "full=true"), ("run=true", "full=false"), ("run=false", "full=false")

    def setUp(self):
        self.doc = workflow("ci.yml")
        self.job = self.doc["jobs"]["verdict"]
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / "home"  # the job's two checkouts: home/ and platform/
        (self.tmp / "platform").symlink_to(PLATFORM)
        (self.tmp / "bin").mkdir()
        (self.tmp / "bin/gh").write_text(FAKE_VERDICT_GH)
        (self.tmp / "bin/gh").chmod(0o755)
        self.log = self.tmp / "log"
        self.git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        self.base = self.commit({"docs/runbooks/a.md": "a", "README.md": "b", "CLAUDE.md": "c", "roles/x/tasks/main.yml": "d",
                                 "examples/instance-home/docs/tenant-versions.md": "e", "compat.yml": "f"})

    def git(self, cwd, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
                              cwd=cwd, env=child_env(), capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, changes):
        for path, text in changes.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "x")
        return self.git(self.repo, "rev-parse", "HEAD")

    def merge(self, changes):
        """A pull request's merge commit: its first parent is the base."""
        self.git(self.repo, "checkout", "-q", "-b", "pr")
        self.commit(changes)
        self.git(self.repo, "checkout", "-q", "main")
        self.git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")

    def world(self, event="pull_request", head=None, pulls=True, pushes=()):
        """GitHub holding a record of HEAD's tree, of a green ci.yml run (of `event`, of commit `head`) and the pull request merged as HEAD."""
        tree, merged = self.git(self.repo, "rev-parse", "HEAD^{tree}"), self.git(self.repo, "rev-parse", "HEAD")
        run = {"id": 7, "head_sha": head or self.PR_HEAD, "path": ".github/workflows/ci.yml", "event": event, "conclusion": "success",
               "repository": {"id": 1}, "head_repository": {"id": 1}, "html_url": "https://example/runs/7"}
        pull = {"merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": merged, "head": {"sha": self.PR_HEAD, "repo": {"full_name": self.REPO}}}
        return {"artifacts": [{"name": f"ci-green-{tree}", "expired": False,
                               "workflow_run": {"id": 7, "repository_id": 1, "head_repository_id": 1}}],
                "runs": {"7": run}, "pulls": [pull] if pulls else [], "pushes": list(pushes)}

    def env(self, world=None, **extra):
        self.log.write_text("")
        return child_env({"PATH": f"{self.tmp / 'bin'}:{caller_path()}", "GH_TOKEN": "t", "GITHUB_REPOSITORY": self.REPO,
                          "GITHUB_SHA": self.git(self.repo, "rev-parse", "HEAD"), "GITHUB_WORKSPACE": str(self.tmp), "CI_VERDICT_WAIT": "0", "FAKE_LOG": str(self.log),
                          "FAKE_WORLD": json.dumps(world or {"artifacts": [], "runs": {}, "pulls": [], "pushes": []}), **extra})

    def step(self, event, before="", world=None):
        """(run, full, the summary) the verdict step writes for an event."""
        step = self.job["steps"][2]
        out, summary = self.tmp / "out", self.tmp / "summary"
        out.write_text("")
        summary.write_text("")
        r = subprocess.run(github_shell(self.doc, self.job, step), cwd=self.repo, capture_output=True, text=True, check=False,
                           env=self.env(world, EVENT=event, BEFORE=before, DOCS=step["env"]["DOCS"], GITHUB_OUTPUT=str(out),
                                        GITHUB_STEP_SUMMARY=str(summary)))
        self.assertEqual(r.returncode, 0, r.stderr)
        tree, run, full = out.read_text().splitlines()
        self.assertEqual(tree, "tree=" + self.git(self.repo, "rev-parse", "HEAD^{tree}"))
        return run, full, summary.read_text()

    def calls(self):
        return self.log.read_text().splitlines()

    def test_the_job_checks_out_two_commits_and_the_platform_at_the_pin_and_reads_only(self):
        self.assertEqual((self.job["needs"], self.job["permissions"]), ("pin", {"actions": "read", "contents": "read", "pull-requests": "read"}))
        self.assertNotIn("if", self.job)
        self.assertEqual(self.job["outputs"], {k: f"${{{{ steps.verdict.outputs.{k} }}}}" for k in ("tree", "run", "full")})
        self.assertEqual(self.job["defaults"], {"run": {"working-directory": "home"}})  # the script judges the checkout it runs in
        home, platform, step = self.job["steps"]
        self.assertEqual(home, {"uses": CHECKOUT, "with": {"path": "home", "fetch-depth": 2, "persist-credentials": False}})
        self.assertEqual(platform, {"uses": CHECKOUT, "with": {"repository": "${{ env.PLATFORM_REPOSITORY }}", "ref": "${{ needs.pin.outputs.sha }}",
                                                               "path": "platform", "persist-credentials": False}})
        self.assertEqual(step["env"], {"GH_TOKEN": "${{ github.token }}", "EVENT": "${{ inputs.platform_sha && 'drift' || github.event_name }}",
                                       "BEFORE": "${{ github.event.before }}", "DOCS": DOCS})
        self.assertNotIn("${{", step["run"])
        self.assertEqual(step["run"].count("$GITHUB_WORKSPACE/platform/scripts/ci-verdict.sh"), 1)  # no copy of it here: every call is that file's

    def test_no_documentation_path_is_read_by_a_job_a_documentation_only_change_skips(self):
        """The set skips HEAVY and OWN: what those jobs run must read none of it. The example's own docs/ and README.md are not in it."""
        for path in DOCS.split():
            self.assertTrue((ROOT / path).exists(), path)
        jobs = self.doc["jobs"]
        skipped = "\n".join(yaml.safe_dump(jobs[name]) for name in (*HEAVY, *OWN))
        read = [ROOT / f for f in re.findall(r"(?:home|\.\.)/(scripts/[\w.-]+)", skipped)] + sorted((ROOT / "terraform").rglob("*.tf*")) \
            + [WF / CHECK_WF, ROOT / "scripts/compat-check.py"]
        self.assertGreater(len(read), 5)
        for f in read:
            with self.subTest(file=f.relative_to(ROOT).as_posix()):
                self.assertNotRegex(f.read_text(), r"\bdocs/|README|CLAUDE\.md")

    def test_a_push_of_a_tree_the_merged_pull_requests_run_passed_runs_nothing_more(self):
        self.commit({"roles/x/tasks/main.yml": "d2"})
        run, full, why = self.step("push", self.base, self.world())
        self.assertEqual((run, full), self.NOTHING)
        self.assertIn("already passed in https://example/runs/7", why)

    def test_a_push_runs_everything_when_the_record_is_not_the_merged_pull_requests_run(self):
        self.commit({"roles/x/tasks/main.yml": "d2"})
        for case, world in (("no record", None), ("a dispatched run's record", self.world(event="workflow_dispatch")),
                            ("a platform-drift run's record", self.world(event="schedule")),
                            ("another branch's run", self.world(head="5" * 40)), ("no pull request merged", self.world(pulls=False))):
            with self.subTest(case):
                self.assertEqual(self.step("push", self.base, world)[:2], self.ALL)

    def test_a_documentation_only_push_runs_the_light_jobs_alone_only_onto_a_commit_whose_own_push_ran_green(self):
        self.commit({"docs/runbooks/a.md": "a2", "README.md": "b2", "CLAUDE.md": "c2"})
        green = {"head_sha": self.base, "head_branch": "main", "event": "push", "conclusion": "success", "html_url": "https://example/runs/9"}
        world = {"artifacts": [], "runs": {}, "pulls": [], "pushes": [green]}
        run, full, why = self.step("push", self.base, world)
        self.assertEqual((run, full), self.DOCS_ONLY)
        self.assertEqual(why, f"Only documentation changed since `{self.base}`, which passed in https://example/runs/9: "
                              "only lint, unit and history-scan run.\n")
        self.assertEqual(self.step("push", self.base)[:2], self.ALL)

    def test_a_documentation_only_pull_request_runs_the_light_jobs_alone_and_asks_github_nothing(self):
        self.merge({"docs/new.md": "n", "CLAUDE.md": "c2"})
        self.assertEqual(self.step("pull_request", world=self.world())[:2], self.DOCS_ONLY)
        self.assertEqual(self.calls(), [])

    def test_a_change_outside_the_documentation_set_runs_everything(self):
        for path in ("roles/x/tasks/main.yml", "examples/instance-home/docs/tenant-versions.md", "examples/instance-home/README.md",
                     "compat.yml", "LICENSE", "docs.yml"):
            with self.subTest(path=path):
                self.merge({path: "changed", "docs/new.md": path})
                self.assertEqual(self.step("pull_request")[:2], self.ALL)
                self.git(self.repo, "branch", "-q", "-D", "pr")

    def test_a_dispatched_run_and_a_platform_drift_run_run_everything_and_ask_github_nothing(self):
        """`drift` is what EVENT is in a run platform-drift.yml calls: it tests another platform, so no record speaks for it."""
        self.merge({"docs/new.md": "n"})
        for event in ("workflow_dispatch", "drift"):
            with self.subTest(event=event):
                self.assertEqual(self.step(event, self.base, self.world())[:2], self.ALL)
                self.assertEqual(self.calls(), [])

    def test_the_gate_step(self):
        gate = self.doc["jobs"]["ci-gate"]
        decide = gate["steps"][3]
        self.assertNotIn("${{", decide["run"])
        ok3, ok2, skip3, skip2 = "success success success", "success success", "skipped skipped skipped", "skipped skipped"
        for case, want, answers, light, heavy, own, *upstream in (
                ("every job passed", 0, ("true", "true", "true"), ok3, ok2, ok2),
                ("a tree that had passed: nothing ran", 0, ("false", "false", "false"), skip3, skip2, skip2),
                ("documentation only: the light jobs passed, the rest skipped", 0, ("true", "false", "false"), ok3, skip2, skip2),
                ("documentation only, history-scan skipped", 1, ("true", "false", "false"), "success success skipped", skip2, skip2),
                ("documentation only, unit failed", 1, ("true", "false", "false"), "success failure success", skip2, skip2),
                ("documentation only, yet caddy failed", 1, ("true", "false", "false"), ok3, "skipped failure", skip2),
                ("a full run, caddy skipped", 1, ("true", "true", "true"), ok3, "success skipped", ok2),
                ("a full run, terraform skipped", 1, ("true", "true", "true"), ok3, ok2, "success skipped"),
                ("a full run, home-check failed", 1, ("true", "true", "true"), ok3, ok2, "failure success"),
                ("a full run, lint cancelled", 1, ("true", "true", "true"), "cancelled success success", ok2, ok2),
                ("a tree that had passed, yet lint failed", 1, ("false", "false", "false"), "failure skipped skipped", skip2, skip2),
                ("a platform-drift run: its two own jobs skipped", 0, ("true", "true", "false"), ok3, ok2, skip2),
                ("a platform-drift run, caddy skipped", 1, ("true", "true", "false"), ok3, "success skipped", skip2),
                ("a platform-drift run, home-on failed", 1, ("true", "true", "false"), ok3, "failure success", skip2),
                ("pin failed, so verdict was skipped", 1, ("", "", ""), skip3, skip2, skip2, "failure", "skipped"),
                ("verdict failed", 1, ("", "", ""), skip3, skip2, skip2, "success", "failure"),
                ("verdict was cancelled after giving its answers", 1, ("false", "false", "false"), skip3, skip2, skip2, "success", "cancelled"),
                ("verdict gave run alone", 1, ("true", "", ""), ok3, ok2, ok2)):
            with self.subTest(case):
                pin, verdict = upstream or ("success", "success")
                r = subprocess.run(github_shell(self.doc, gate, decide), cwd=self.repo, capture_output=True, text=True, check=False,
                                   env=self.env(RUN=answers[0], FULL=answers[1], OWN_FULL=answers[2], PIN=pin, VERDICT=verdict,
                                                LIGHT=light, HEAVY=heavy, OWN=own))
                self.assertEqual(r.returncode, want, r.stderr)
        self.assertEqual(self.calls(), [])

    def test_the_record_is_named_for_the_tree_the_gate_checked_out_and_no_other(self):
        gate = self.doc["jobs"]["ci-gate"]
        name = gate["steps"][4]
        tree = self.git(self.repo, "rev-parse", "HEAD^{tree}")
        for given, rc, want in ((tree, 0, f"name=ci-green-{tree}\n"), ("5" * 40, 1, "")):
            with self.subTest(tree=given):
                out = self.tmp / "out"
                out.write_text("")
                r = subprocess.run(github_shell(self.doc, gate, name), cwd=self.repo, capture_output=True, text=True, check=False,
                                   env=self.env(TREE=given, GITHUB_OUTPUT=str(out), RUNNER_TEMP=str(self.tmp)))
                self.assertEqual((r.returncode, out.read_text()), (rc, want), r.stderr)


FAKE_DRIFT_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_LOG"
case "$*" in
  "release view "*) echo "$FAKE_LATEST" ;;
  "api repos/o/homelab-platform/releases --paginate "*) printf '%s\\n' $FAKE_TAGS ;;
  "api repos/o/homelab-platform/commits/tags/"*) echo "$FAKE_SHA" ;;
  *) exit 1 ;;
esac
"""


class Drift(unittest.TestCase):
    """platform-drift.yml: CI's jobs at the newest platform release inside compat.yml's range, and the issue; never required."""

    def setUp(self):
        self.doc = workflow(DRIFT_WF)
        self.jobs = self.doc["jobs"]

    def test_it_is_scheduled_or_dispatched_and_only_the_issue_job_may_write(self):
        self.assertEqual(set(self.doc[True]), {"schedule", "workflow_dispatch"})
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(list(self.jobs), ["newest", "test", "issue"])
        self.assertNotIn("permissions", self.jobs["newest"])
        self.assertEqual(self.jobs["issue"]["permissions"], {"issues": "write"})
        self.assertEqual((WF / DRIFT_WF).read_text().count("write"), 2)  # the issue job's key and its comment
        self.assertNotIn("secrets.", (WF / DRIFT_WF).read_text())

    def test_the_job_that_runs_platform_code_is_ci_reading_only(self):
        """A called job gets no more than its caller's permissions: these are the ones ci.yml's jobs ask for, all of them read."""
        reads = {"actions": "read", "contents": "read", "pull-requests": "read"}
        self.assertEqual(self.jobs["test"], {"needs": "newest", "if": "needs.newest.outputs.sha != ''", "permissions": reads,
                                             "uses": "./.github/workflows/ci.yml", "with": {"platform_sha": "${{ needs.newest.outputs.sha }}"}})
        ci = workflow("ci.yml")
        asked = [ci["permissions"]] + [j["permissions"] for j in ci["jobs"].values() if "permissions" in j]
        self.assertEqual(len(asked), 2)
        for permissions in asked:
            self.assertLessEqual(permissions.items(), reads.items())

    def test_the_issue_job_checks_nothing_out_and_does_not_wait_for_the_tests(self):
        issue = self.jobs["issue"]
        self.assertEqual(issue["needs"], "newest")
        (step,) = issue["steps"]
        self.assertNotIn("uses", step)
        self.assertEqual(step["env"], {"GH_TOKEN": "${{ github.token }}", "PLATFORM": "${{ github.repository_owner }}/homelab-platform",
                                       "PIN": "${{ needs.newest.outputs.pin }}", "LATEST": "${{ needs.newest.outputs.latest }}"})
        self.assertNotIn("${{", step["run"])
        self.assertNotIn("platform/", step["run"])

    def find(self, compat, latest, tags, sha):
        """The `find` step in a directory holding compat and this repository's scripts, against a fake gh: (rc, outputs, output, calls)."""
        newest = self.jobs["newest"]
        (step,) = [s for s in newest["steps"] if s.get("id") == "find"]
        self.assertEqual(step["env"], {"GH_TOKEN": "${{ github.token }}", "PLATFORM": "${{ github.repository_owner }}/homelab-platform"})
        self.assertNotIn("${{", step["run"])
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "compat.yml").write_text(compat)
            (d / "scripts").symlink_to(ROOT / "scripts")
            (d / "bin").mkdir()
            (d / "bin/gh").write_text(FAKE_DRIFT_GH)
            (d / "bin/gh").chmod(0o755)
            (d / "bin/python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            (d / "bin/python3").chmod(0o755)
            for f in ("out", "log"):
                (d / f).write_text("")
            r = subprocess.run(github_shell(self.doc, newest, step), cwd=d, capture_output=True, text=True, check=False,
                               env=child_env({"PATH": f"{d / 'bin'}:{caller_path()}", "GITHUB_OUTPUT": str(d / "out"), "FAKE_LOG": str(d / "log"),
                                              "PLATFORM": "o/homelab-platform", "GH_TOKEN": "t", "FAKE_LATEST": latest,
                                              "FAKE_TAGS": " ".join(tags), "FAKE_SHA": sha}))
            outputs = dict(line.split("=", 1) for line in (d / "out").read_text().splitlines())
            return r.returncode, outputs, r.stdout + r.stderr, (d / "log").read_text().splitlines()

    def test_the_newest_release_inside_the_range_is_resolved_through_its_tag_to_a_full_sha(self):
        compat = '---\nplatform: ">=v0.6.2 <v1.0.0"\nci_platform: v0.7.0\nci_platform_sha: {}\n'.format("a" * 64)
        tags = ["v1.0.0", "v0.7.1", "v0.10.0", "v0.7.0", "v0.6.2", "v0.6.1"]
        for sha in ("b" * 64, "c" * 40):
            with self.subTest(sha=sha):
                rc, outputs, out, calls = self.find(compat, "v1.0.0", tags, sha)
                self.assertEqual((rc, outputs), (0, {"pin": "v0.7.0", "latest": "v1.0.0", "sha": sha}), out)
                self.assertEqual(calls[-1], "api repos/o/homelab-platform/commits/tags/v0.10.0 --jq .sha")
        self.assertEqual(self.jobs["newest"]["outputs"], {k: f"${{{{ steps.find.outputs.{k} }}}}" for k in ("pin", "latest", "sha")})

    def test_no_commit_is_named_while_ci_platform_is_the_newest_inside_the_range(self):
        compat = '---\nplatform: ">=v0.6.2 <v0.7.1"\nci_platform: v0.7.0\n'
        rc, outputs, out, calls = self.find(compat, "v0.7.1", ["v0.7.1", "v0.7.0", "v0.6.2"], "b" * 64)
        self.assertEqual((rc, outputs), (0, {"pin": "v0.7.0", "latest": "v0.7.1", "sha": ""}), out)
        self.assertEqual([c for c in calls if "/commits/" in c], [])

    def test_anything_but_a_full_sha_a_version_or_a_range_fails_the_job(self):
        good = '---\nplatform: ">=v0.6.2 <v1.0.0"\nci_platform: v0.7.0\n'
        tags = ["v0.7.1", "v0.7.0"]
        for label, compat, latest, given, sha in (
                ("a short sha", good, "v0.7.1", tags, "b" * 7), ("a branch", good, "v0.7.1", tags, "main"), ("no sha", good, "v0.7.1", tags, ""),
                ("an unquoted range", good.replace('"', ""), "v0.7.1", tags, "b" * 64),
                ("no release inside the range", good, "v1.0.0", ["v1.0.0", "v0.6.1"], "b" * 64),
                ("a latest that is no version", good, "nightly", tags, "b" * 64),
                ("no ci_platform", '---\nplatform: ">=v0.6.2 <v1.0.0"\n', "v0.7.1", tags, "b" * 64)):
            with self.subTest(case=label):
                rc, outputs, out, _ = self.find(compat, latest, given, sha)
                self.assertNotEqual(rc, 0, out)
                self.assertEqual(outputs, {})


if __name__ == "__main__":
    unittest.main()
