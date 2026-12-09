#!/usr/bin/env python3
"""Checks the home side's reusable workflows: three trees (the caller's instance, the home repository at the commit its
caller pins, the platform at the commit the caller's platform callers pin), the mode check before any secret, check mode
that changes nothing, shared roles that come from the platform, and home-check, which holds no secret and runs
compat-check.py with the platform's tags. Needs the platform checked out beside this repository."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import caller_path, child_env, isolate  # noqa: E402

isolate()  # in-process production code starts its children under the allow-list

WF = ROOT / ".github/workflows"
HOME = {"home-db-host.yml": ("db", "db_tailnet_address"), "home-app-host.yml": ("app", "app_tailnet_address")}
PROXMOX = "home-proxmox-host.yml"
PLAN_WF, APPLY_WF = "home-proxmox-plan.yml", "home-proxmox-apply.yml"
CHECK_WF = "home-check.yml"
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
CALLER_REF = "${{ inputs.checkout == 'main' && 'main' || inputs.checkout == 'sha' && github.sha || 'checkout-is-not-sha-or-main' }}"
TREES = [{"ref": CALLER_REF, "persist-credentials": False},
         {"repository": "${{ job.workflow_repository || github.repository }}", "ref": "${{ job.workflow_sha || 'unresolved-home-commit' }}",
          "path": "home", "persist-credentials": False},
         {"repository": "${{ inputs.platform_repository }}", "ref": "${{ inputs.platform_ref }}", "path": "platform",
          "persist-credentials": False}]
MODE_STEP = "The mode is check or converge"
PIN_STEP = "The platform is named by repository and full commit SHA"
HOME_ROLES = {"db_host", "app_host", "pve_host"}
HOME_FILES = ["playbooks/db.yml", "playbooks/app.yml", "playbooks/proxmox-host.yml"]
INSTANCE_CHECK = "../../platform/playbooks/instance-check.yml"
PLATFORM_VARS = "-e @playbooks/group_vars/all/versions.yml -e @playbooks/group_vars/all/instance.yml"
TASK_LISTS = ("pre_tasks", "tasks", "post_tasks", "handlers")
MODULE_KEYS = {"ansible.builtin.command", "ansible.builtin.shell", "ansible.builtin.raw", "ansible.builtin.script", "command",
               "shell", "raw", "script", "action", "local_action"}
D = "roles/db_host/tasks/{}.yml".format
P = "roles/pve_host/tasks/{}.yml".format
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
    return yaml.safe_load((WF / name).read_text())


def job(name):
    (only,) = workflow(name)["jobs"].values()
    return only


def step(name, title):
    return next(s for s in job(name)["steps"] if s.get("name") == title)


def play_step(name):
    return next(s for s in job(name)["steps"] if "ansible-playbook" in s.get("run", ""))


FINGERPRINT = "../home/scripts/root-fingerprint.sh"
COMPARE_IF = "always() && steps.before.outcome == 'success'"


def fingerprint_problems(steps, wrapped):
    """What is missing for the root-access fingerprint to wrap the first step whose run contains `wrapped` (a play or a
    terraform command): a `before` save ahead of it, and a compare after it that runs even when it failed."""
    runs = [s.get("run", "") for s in steps]
    at = next((i for i, r in enumerate(runs) if wrapped in r), None)
    if at is None:
        return [f"no step runs {wrapped!r}"]
    saves = [i for i, r in enumerate(runs) if f"bash -s save < {FINGERPRINT}" in r]
    compares = [i for i, r in enumerate(runs) if f"bash -s compare < {FINGERPRINT}" in r]
    out = []
    if not any(i < at and steps[i].get("id") == "before" for i in saves):
        out.append("no step with id before saves the fingerprint ahead of it")
    if not any(i > at and steps[i].get("if") == COMPARE_IF for i in compares):
        out.append(f"no step after it compares the fingerprint with if: {COMPARE_IF}")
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
        self.assertEqual(sorted(p.name for p in WF.glob("home-*.yml")), sorted([*HOME, PROXMOX, PLAN_WF, APPLY_WF, CHECK_WF]))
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

    def test_three_trees_and_the_platform_first_on_the_roles_path(self):
        for name in [*HOME, PROXMOX]:
            j = job(name)
            with self.subTest(name=name):
                checkouts = [j["steps"][i] for i in (0, 1, 3)]
                self.assertEqual([s["uses"] for s in checkouts], [CHECKOUT] * 3)
                self.assertEqual([s["with"] for s in checkouts], TREES)
                self.assertEqual([s.get("uses") for s in j["steps"]].count(CHECKOUT), 3)
                self.assertEqual(j["defaults"], {"run": {"working-directory": "platform"}})
                self.assertEqual(j["env"]["PLATFORM_INSTANCE_DIR"], "../${{ inputs.instance_path }}")
                self.assertEqual(j["env"]["ANSIBLE_ROLES_PATH"], "roles:../home/roles")
                self.assertEqual(j["environment"], "proxmox-${{ inputs.site }}" if name == PROXMOX else "${{ inputs.environment }}")
                local = [s["uses"] for s in j["steps"] if str(s.get("uses", "")).startswith("./")]
                self.assertEqual(local, ["./platform/.github/actions/setup"])
                guard = j["steps"][2]
                self.assertEqual((guard["name"], guard["working-directory"]), (PIN_STEP, "."))  # platform/ does not exist yet
                for s in j["steps"]:
                    if s is not guard:
                        self.assertNotIn("working-directory", s)
                text = (WF / name).read_text()
                for banned in ("GITHUB_WORKSPACE", "github.workspace", "github.workflow_sha", "inputs.home_ref"):
                    self.assertNotIn(banned, text)

    def test_the_play_is_the_home_trees(self):
        for name, (play, address) in HOME.items():
            with self.subTest(name=name):
                self.assertIn(f"ansible-playbook ../home/playbooks/{play}.yml ", play_step(name)["run"])
                self.assertIn(f"-e \"{address}=", play_step(name)["run"])
                first = yaml.safe_load((ROOT / f"playbooks/{play}.yml").read_text())[0]
                self.assertEqual(first["ansible.builtin.import_playbook"], INSTANCE_CHECK)
                self.assertTrue((ROOT / "playbooks" / INSTANCE_CHECK).is_file())
        self.assertIn("ansible-playbook ../home/playbooks/proxmox-host.yml ", play_step(PROXMOX)["run"])
        first = yaml.safe_load((ROOT / "playbooks/proxmox-host.yml").read_text())[0]
        self.assertEqual(first["ansible.builtin.import_playbook"], INSTANCE_CHECK)


class Mode(unittest.TestCase):
    def run_script(self, script, env, cwd):
        return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], cwd=cwd,
                              env=child_env(env), capture_output=True, text=True, check=False)

    def test_the_mode_is_checked_before_any_secret(self):
        for name in [*HOME, PROXMOX]:
            steps = job(name)["steps"]
            titles = [s.get("name", s.get("uses")) for s in steps]
            first_secret = next(i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s))
            with self.subTest(name=name):
                self.assertLess(titles.index(MODE_STEP), first_secret)
                mode = step(name, MODE_STEP)
                self.assertEqual(mode["env"], {"MODE": "${{ inputs.mode }}"})
                self.assertNotIn("if", mode)
                with tempfile.TemporaryDirectory() as d:
                    for given, rc in (("check", 0), ("converge", 0), ("", 1), ("Check", 1), ("plan", 1), ("check\nconverge", 1)):
                        r = self.run_script(mode["run"], {"MODE": given}, d)
                        self.assertEqual(r.returncode, rc, given)
                        self.assertEqual(r.stdout, "" if rc == 0 else "::error::mode is not check or converge; nothing ran.\n", given)

    def test_check_runs_the_play_with_check_and_converge_without(self):
        """A stand-in ansible-playbook records its arguments; --diff never: it would print the rendered secrets."""
        for name, (play, address) in HOME.items():
            s = play_step(name)
            for mode, flagged in (("check", True), ("converge", False)):
                with self.subTest(name=name, mode=mode), tempfile.TemporaryDirectory() as d:
                    bin_dir = Path(d, "bin")
                    bin_dir.mkdir()
                    fake = bin_dir / "ansible-playbook"
                    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
                    fake.chmod(0o755)
                    env = {**{k: "100.64.0.9" for k in ("DB_IP", "VM_IP")}, "MODE": mode, "HOST": "vm-1",
                           "ARGS_FILE": str(Path(d, "args")), "PATH": f"{bin_dir}:{caller_path()}"}
                    r = self.run_script(s["run"], env, d)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    args = Path(d, "args").read_text().splitlines()
                    self.assertEqual(args[0], f"../home/playbooks/{play}.yml")
                    self.assertEqual("--check" in args, flagged)
                    self.assertNotIn("--diff", args)
                    self.assertIn(f"{address}=100.64.0.9", args)
                    self.assertIn(PLATFORM_VARS, " ".join(args))
                    self.assertEqual("--limit" in args, play == "app")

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


class PlatformPin(unittest.TestCase):
    def test_only_a_repository_and_a_full_sha_reach_the_checkout(self):
        sha = "a" * 40
        for name, s in [(n, step(n, PIN_STEP)) for n in (*HOME, PROXMOX, CHECK_WF)] + [
                (f"{n} {j}", next(x for x in steps if x.get("name") == PIN_STEP)) for n, j, steps in terraform_jobs()]:
            self.assertEqual(s["env"], {"REPO": "${{ inputs.platform_repository }}", "REF": "${{ inputs.platform_ref }}"})
            cases = (("o/platform", sha, 0), ("o/platform", "c" * 64, 0), ("o/platform", "main", 1), ("o/platform", "v1.2.3", 1),
                     ("o/platform", sha[:7], 1), ("o/platform", sha.upper(), 1), ("o/platform", f"{sha}\nmain", 1),
                     ("platform", sha, 1), ("o/p/q", sha, 1), ("", sha, 1), ("o/platform", "", 1))
            for repo, ref, rc in cases:
                with self.subTest(name=name, repo=repo, ref=ref), tempfile.TemporaryDirectory() as d:
                    r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", s["run"]], cwd=d,
                                       env=child_env({"REPO": repo, "REF": ref}), capture_output=True, text=True, check=False)
                    self.assertEqual(r.returncode, rc, r.stdout)


SITE_STEP = "The inputs: a plain site with a site file"  # apply's adds: a guest's name as target, first contact only with one
GUARD_IF = "always() && steps.guard.outcome == 'success'"
JOB_LOG = '>> "$RUNNER_TEMP/job.log" 2>&1'
TF_RUN = "../home/scripts/tf-run.sh"
SITES_CHECK = 'python3 ../home/scripts/compat-check.py --sites "$PLATFORM_INSTANCE_DIR"'
PLAIN_GUEST = '[[ "$g" =~ ^[a-z0-9][a-z0-9-]*$ ]]'


def terraform_jobs():
    """(workflow, job id, steps) of every job that runs Terraform on a node."""
    return [(name, j, workflow(name)["jobs"][j]["steps"]) for name in (PLAN_WF, APPLY_WF) for j in workflow(name)["jobs"]]


def runs(steps, needle):
    return [i for i, s in enumerate(steps) if needle in s.get("run", "")]


class PlanApply(unittest.TestCase):
    """home-proxmox-plan.yml and home-proxmox-apply.yml (spec 5.3, 5.5): retire, plan, apply on the node, as homelab."""

    def test_inputs_and_outputs(self):
        common = {"instance_path": ("string", "."), "site": ("string", None), "platform_repository": ("string", None),
                  "platform_ref": ("string", None), "checkout": ("string", "sha")}
        extra = {APPLY_WF: {"target_guest": ("string", ""), "first_contact": ("boolean", False)}, PLAN_WF: {}}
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

    def test_retire_then_plan_then_apply(self):
        jobs = workflow(APPLY_WF)["jobs"]
        self.assertEqual(list(jobs), ["retire", "plan", "apply"])
        self.assertEqual(jobs["retire"]["if"], "inputs.target_guest == ''")
        self.assertEqual(jobs["plan"]["needs"], "retire")
        self.assertEqual(jobs["plan"]["if"], "${{ !cancelled() && (needs.retire.result == 'success' || needs.retire.result == 'skipped') }}")
        self.assertEqual(jobs["apply"]["needs"], "plan")
        # A skipped retire must not skip the apply (an implicit success() spans the whole needs chain).
        self.assertEqual(jobs["apply"]["if"], "${{ !cancelled() && needs.plan.result == 'success' }}")
        self.assertEqual(list(workflow(PLAN_WF)["jobs"]), ["plan"])

    def test_each_job_in_the_nodes_environment_and_queue_with_three_trees(self):
        for name, j, steps in terraform_jobs():
            job_ = workflow(name)["jobs"][j]
            with self.subTest(name=name, job=j):
                self.assertEqual(job_["environment"], "proxmox-${{ inputs.site }}")
                self.assertEqual(job_["concurrency"], {"group": "proxmox-${{ inputs.site }}", "cancel-in-progress": False})
                self.assertEqual(job_["defaults"], {"run": {"working-directory": "platform"}})
                self.assertEqual(job_["env"], {"PLATFORM_INSTANCE_DIR": "../${{ inputs.instance_path }}"})
                self.assertEqual([steps[i]["uses"] for i in (0, 1, 3)], [CHECKOUT] * 3)
                self.assertEqual([steps[i]["with"] for i in (0, 1, 3)], TREES)
                self.assertEqual([s.get("uses") for s in steps].count(CHECKOUT), 3)
                self.assertEqual((steps[2]["name"], steps[2]["working-directory"]), (PIN_STEP, "."))
                self.assertEqual([s["uses"] for s in steps if str(s.get("uses", "")).startswith("./")], ["./platform/.github/actions/setup"])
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
                    env = {"SITE": site, "TARGET": target, "FIRST_CONTACT": first, "PLATFORM_INSTANCE_DIR": str(Path(d, "inst"))}
                    env = {k: v for k, v in env.items() if k in (s.get("env") or {}) or k == "PLATFORM_INSTANCE_DIR"}
                    r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", s["run"]], cwd=d,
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
        for needle in ("root-only.sh /var/lib/homelab/root-only/site.json", "pct pending", "guest-host-key.sh"):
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
                summaries = runs(steps, "../home/scripts/summary.py render")
                self.assertEqual(len(summaries), 1)
                self.assertGreater(summaries[0], guard[0])
                self.assertEqual(steps[summaries[0]]["if"], GUARD_IF)
                self.assertIn('>> "$GITHUB_STEP_SUMMARY"', steps[summaries[0]]["run"])
                for i, s in enumerate(steps):
                    if i != summaries[0]:
                        self.assertNotIn("GITHUB_STEP_SUMMARY", s.get("run", ""))
                for needle in (TF_RUN, "root-only.sh", "pct pending", "guest-host-key.sh", "summary.py gate"):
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
                    for f in ("../home/scripts/compat-check.py", "../home/schemas/site.schema.json"):
                        self.assertIn(f, steps[i]["run"])
                for i in runs(steps, "while read -r g"):
                    self.assertIn(PLAIN_GUEST, steps[i]["run"])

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
        self.assertEqual(plan_job["outputs"], {"commit": "${{ steps.commit.outputs.sha }}", "plan": "${{ steps.plan.outputs.sha256 }}"})
        plan_step = next(s for s in plan_job["steps"] if s.get("id") == "plan")
        self.assertTrue("plan.sha256" in plan_step["run"] and '>> "$GITHUB_OUTPUT"' in plan_step["run"])

    def test_apply_applies_the_plan_it_read_then_root_only(self):
        steps = workflow(APPLY_WF)["jobs"]["apply"]["steps"]
        same = next(s for s in steps if "PLANNED" in (s.get("env") or {}))
        self.assertEqual(same["env"]["PLANNED"], "${{ needs.plan.outputs.commit }}")
        apply_ = runs(steps, f'{TF_RUN} "$SITE" apply "$PLAN"')[0]
        self.assertEqual(steps[apply_]["env"]["PLAN"], "${{ needs.plan.outputs.plan }}")
        root_only = runs(steps, "root-only.sh /var/lib/homelab/root-only/site.json")
        self.assertTrue(root_only and min(root_only) > apply_ > steps.index(same))
        self.assertNotIn("--check", steps[root_only[0]]["run"])
        self.assertEqual(workflow(APPLY_WF)["jobs"]["apply"]["outputs"], {"host_key": "${{ steps.first-contact.outputs.host_key }}"})


class HomeCheck(unittest.TestCase):
    def test_it_is_called_with_the_platform_pin_only_and_reads(self):
        doc = workflow(CHECK_WF)
        self.assertEqual(set(doc[True]), {"workflow_call"})
        call = doc[True]["workflow_call"]
        self.assertEqual(set(call), {"inputs"})
        self.assertEqual({k: (v["type"], v["required"]) for k, v in call["inputs"].items()},
                         {"platform_repository": ("string", True), "platform_ref": ("string", True)})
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
        self.assertEqual(steps[2]["name"], PIN_STEP)
        self.assertEqual([s["uses"] for s in steps if str(s.get("uses", "")).startswith("./")], ["./platform/.github/actions/setup"])
        self.assertEqual(job(CHECK_WF)["env"], {"PLATFORM_INSTANCE_DIR": ".."})  # the caller's tree, for the setup action

    def test_it_runs_compat_check_from_the_home_tree_last(self):
        last = job(CHECK_WF)["steps"][-1]
        self.assertEqual(last["run"].strip(), "python3 home/scripts/compat-check.py . home/compat.yml platform")
        self.assertNotIn("working-directory", last)
        self.assertTrue((ROOT / "scripts/compat-check.py").is_file())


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


if __name__ == "__main__":
    unittest.main()
