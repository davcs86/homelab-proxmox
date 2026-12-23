#!/usr/bin/env python3
"""Offline checks of templates/app-deploy/deploy.yml: pins, secret handling, and the 1Password source/report shell steps."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
from child_env import child_env, isolate  # noqa: E402

isolate()  # in-process production code starts its children under the allow-list

TEMPLATE = (ROOT / "templates/app-deploy/deploy.yml").read_text()
WORKFLOW = yaml.safe_load(TEMPLATE)
PINS = yaml.safe_load((ROOT / "playbooks/group_vars/all/pins.yml").read_text())
STEPS = WORKFLOW["jobs"]["deploy"]["steps"]
SECRETS = ["TS_AUTHKEY", "DEPLOY_SSH_KEY", "DEPLOY_KNOWN_HOSTS", "APP_ENV"]


def step(name_start):
    return next(s for s in STEPS if str(s.get("name", "")).startswith(name_start))


def run_step(s, env, **extra):
    with tempfile.TemporaryDirectory() as d:
        out, summary = Path(d, "out"), Path(d, "summary")
        out.touch()
        summary.touch()
        full = child_env({"GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary), **env})
        r = subprocess.run(["bash", "-e", "-c", s["run"]], env=full, capture_output=True, text=True, check=False, **extra)
        return r, out.read_text(), summary.read_text()


class Pins(unittest.TestCase):
    def test_every_action_is_pinned_by_commit(self):
        refs = re.findall(r"uses:\s*(\S+)", TEMPLATE)
        self.assertTrue(refs)
        for ref in refs:
            self.assertRegex(ref, r"@[0-9a-f]{40}$", ref)

    def test_pins_match_the_pins_file(self):
        load = step("Load secrets from 1Password")["uses"].split("@")[1]
        self.assertEqual(load, PINS["app_deploy_op_load_action"])
        self.assertEqual(WORKFLOW["env"]["OP_CLI_VERSION"], "2.40.0")
        self.assertEqual(WORKFLOW["env"]["OP_CLI_SHA256"], PINS["app_deploy_op_cli_sha256"])
        self.assertEqual(WORKFLOW["env"]["OP_CLI_VERSION"], PINS["app_deploy_op_cli_version"])

    def test_tailscale_matches_the_edge_pins(self):
        pins = yaml.safe_load((PLATFORM / "versions.yml").read_text())
        self.assertEqual(WORKFLOW["env"]["TAILSCALE_VERSION"], pins["tailscale_package_version"])
        self.assertEqual(WORKFLOW["env"]["TAILSCALE_SHA256"], pins["tailscale_tgz_amd64_sha256"])

    def test_the_cli_is_installed_before_the_action_so_the_action_never_downloads_latest(self):
        names = [s.get("name", "") for s in STEPS]
        self.assertLess(names.index("1Password CLI (pinned, checksum-verified)"), names.index("Load secrets from 1Password"))
        self.assertIn("sha256sum -c -", step("1Password CLI")["run"])


class Hygiene(unittest.TestCase):
    def test_no_checkout_leaves_the_token_in_the_clone(self):
        for name, j in WORKFLOW["jobs"].items():
            for i, s in enumerate(j["steps"]):
                if str(s.get("uses", "")).startswith("actions/checkout@"):
                    with self.subTest(job=name, step=i):
                        self.assertIs(s.get("with", {}).get("persist-credentials"), False)

    def test_no_input_is_written_into_a_script(self):
        for name, j in WORKFLOW["jobs"].items():
            for i, s in enumerate(j["steps"]):
                with self.subTest(job=name, step=i):
                    self.assertNotIn("${{", s.get("run", ""))


class Confirm(unittest.TestCase):
    """GitHub does not enforce an environment's reviewers on a private repository: production is gated by the workflow's
    first job, from main only and with its name typed, before anything is built or a secret is read."""
    JOB = WORKFLOW["jobs"]["confirm"]

    def test_it_is_the_first_job_with_no_environment_no_secret_and_no_token_and_every_other_job_waits_for_it(self):
        self.assertEqual(list(WORKFLOW["jobs"]), ["confirm", "build", "deploy"])
        self.assertEqual(set(self.JOB), {"runs-on", "timeout-minutes", "permissions", "steps"})
        self.assertEqual(self.JOB["permissions"], {})
        (s,) = self.JOB["steps"]
        self.assertEqual(set(s), {"name", "env", "run"})
        self.assertNotIn("secrets.", yaml.dump(self.JOB))
        self.assertEqual((WORKFLOW["jobs"]["build"]["needs"], WORKFLOW["jobs"]["deploy"]["needs"]), ("confirm", "build"))
        for name in ("build", "deploy"):  # an `if` with always() or failure() would run it past a refused confirm
            self.assertNotIn("if", WORKFLOW["jobs"][name])
        given = WORKFLOW[True]["workflow_dispatch"]["inputs"]
        self.assertEqual(given["confirm"], {"description": "For production, the word production, typed", "type": "string", "default": ""})
        self.assertEqual(given["environment"]["options"], ["staging", "production"])

    def test_it_checks_the_environment_the_deploy_job_runs_in(self):
        (s,) = self.JOB["steps"]
        self.assertEqual(s["env"], {"ENVIRONMENT": "${{ inputs.environment || 'staging' }}", "REF": "${{ github.ref }}",
                                    "CONFIRM": "${{ inputs.confirm }}"})
        self.assertEqual(WORKFLOW["jobs"]["deploy"]["environment"], s["env"]["ENVIRONMENT"])

    def test_production_runs_only_from_main_with_production_typed(self):
        (s,) = self.JOB["steps"]
        main = "refs/heads/main"
        cases = (("staging", main, "", 0), ("staging", "refs/heads/feature", "", 0), ("staging", "refs/pull/7/merge", "x", 0),
                 ("production", main, "production", 0), ("production", main, "", 1), ("production", main, "Production", 1),
                 ("production", main, "production\n", 1), ("production", main, "yes", 1), ("production", "refs/heads/feature", "production", 1),
                 ("production", "refs/tags/main", "production", 1), ("production", "refs/heads/main-2", "production", 1),
                 ("production", "main", "production", 1), ("production", "", "production", 1), ("prod", main, "production", 1),
                 ("", main, "production", 1), ("staging\nproduction", main, "", 1))
        for environment, ref, typed, rc in cases:
            with self.subTest(environment=environment, ref=ref, typed=typed):
                r, out, summary = run_step(s, {"ENVIRONMENT": environment, "REF": ref, "CONFIRM": typed})
                self.assertEqual((r.returncode, out, summary, r.stderr), (rc, "", "", ""))
                self.assertEqual((r.stdout.count("::error::"), r.stdout.count("nothing ran.")), (rc, rc), r.stdout)


class SecretHandling(unittest.TestCase):
    def test_the_token_is_only_in_the_source_check_and_the_load_step(self):
        holders = [s.get("name") for s in STEPS if "OP_SERVICE_ACCOUNT_TOKEN" in yaml.dump(s)]
        self.assertEqual(holders, ["Choose the secret source (1Password when its token is usable, else GitHub secrets)", "Load secrets from 1Password"])
        self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", yaml.dump(WORKFLOW["jobs"]["deploy"].get("env", {})))
        self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", yaml.dump(WORKFLOW.get("env", {})))

    def test_the_load_step_exports_nothing_to_the_environment_and_falls_back(self):
        s = step("Load secrets from 1Password")
        self.assertIs(s["with"]["export-env"], False)
        self.assertIs(s["continue-on-error"], True)
        refs = {k: v for k, v in s["env"].items() if str(v).startswith("op://")}
        self.assertEqual(set(refs), {"TS_AUTHKEY", "TS_AUTHKEY_EXPIRES", "DEPLOY_SSH_KEY", "DEPLOY_KNOWN_HOSTS", "APP_ENV"})
        for ref in refs.values():
            self.assertTrue(ref.startswith("op://${{ vars.OP_VAULT }}/"), ref)
        self.assertTrue(refs["DEPLOY_SSH_KEY"].endswith("?ssh-format=openssh"))

    def test_every_use_of_a_secret_goes_through_the_dual_source_expression(self):
        for name in SECRETS:
            bare = [m for m in re.finditer(rf"secrets\.{name}\b", TEMPLATE) if not TEMPLATE[max(0, m.start() - 40):m.start()].endswith(f"steps.op.outputs.{name} || ")
                    and "!= ''" not in TEMPLATE[max(0, m.start() - 60):m.start() + 40]]
            self.assertEqual(bare, [], name)
        self.assertIn("steps.op.outputs.TS_AUTHKEY_EXPIRES || vars.TS_AUTHKEY_EXPIRES", TEMPLATE)

    def test_no_secret_is_exported_to_later_steps(self):
        self.assertNotIn("GITHUB_ENV", step("Choose the secret source")["run"])
        for s in STEPS:
            if "run" in s and s.get("name") != "SSH credentials (files only, host key pinned)":
                self.assertNotIn("DEPLOY_SSH_KEY >>", s["run"])


class SourceStep(unittest.TestCase):
    S = step("Choose the secret source")

    def op(self, token="", expires="", **kw):
        r, out, _ = run_step(self.S, {"OP_TOKEN": token, "OP_EXPIRES": expires}, **kw)
        return r, out.strip()

    def test_no_token_means_github_secrets(self):
        r, out = self.op()
        self.assertEqual((r.returncode, out), (0, "op=false"))

    def test_token_without_expiry_uses_1password(self):
        self.assertEqual(self.op("t")[1], "op=true")

    def test_far_expiry_is_quiet(self):
        r, out = self.op("t", (date.today() + timedelta(days=200)).isoformat())
        self.assertEqual(out, "op=true")
        self.assertNotIn("::warning::", r.stdout)

    def test_expiry_inside_14_days_warns_but_still_uses_1password(self):
        r, out = self.op("t", (date.today() + timedelta(days=5)).isoformat())
        self.assertEqual(out, "op=true")
        self.assertIn("::warning::The 1Password service account token expires in", r.stdout)

    def test_expired_token_falls_back_with_a_warning(self):
        r, out = self.op("t", (date.today() - timedelta(days=3)).isoformat())
        self.assertEqual(out, "op=false")
        self.assertIn("::warning::The 1Password service account token expired", r.stdout)

    def test_an_unreadable_date_fails_loudly(self):
        r, _ = self.op("t", "not-a-date")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("::error::OP_TOKEN_EXPIRES is not a date: not-a-date", r.stdout)


class ReportStep(unittest.TestCase):
    S = step("Report where each secret came from")

    def report(self, wanted="true", outcome="success", **sources):
        env = {"OP_WANTED": wanted, "OP_OUTCOME": outcome, **{f"S_{n}": sources.get(n, "1password") for n in SECRETS}}
        r, _, summary = run_step(self.S, env)
        return r, summary

    def test_all_from_1password_is_clean(self):
        r, summary = self.report()
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("::warning::", r.stdout)
        self.assertIn("- DEPLOY_SSH_KEY: 1password", summary)

    def test_a_failed_load_that_fell_back_is_visible(self):
        r, summary = self.report(outcome="failure", **{n: "github" for n in SECRETS})
        self.assertEqual(r.returncode, 0)
        self.assertIn("1Password was configured but the load did not succeed", r.stdout)
        self.assertEqual(r.stdout.count("came from the GitHub secret"), 4)
        self.assertIn("- APP_ENV: github", summary)

    def test_github_only_setups_are_not_nagged(self):
        r, _ = self.report(wanted="false", outcome="skipped", **{n: "github" for n in SECRETS})
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("::warning::", r.stdout)

    def test_a_secret_in_neither_source_fails_the_job(self):
        r, _ = self.report(wanted="false", outcome="skipped", **{**{n: "github" for n in SECRETS}, "APP_ENV": "MISSING"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error::APP_ENV is in neither 1Password nor the GitHub secrets", r.stdout)


if __name__ == "__main__":
    unittest.main()
