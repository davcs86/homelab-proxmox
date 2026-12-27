#!/usr/bin/env python3
"""Checks scripts/bump_proxmox.py (release choice, the pairing with the platform, the caller rewrite), its run against a
fake gh and a git without a remote, and home-bump-proxmox.yml. Needs the platform checked out beside this repository;
its bump_platform.py and check_instance.py load an instance, this repository's example."""
import base64
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
EXAMPLE = ROOT / "examples/instance-home"
os.environ["PLATFORM_INSTANCE_DIR"] = str(EXAMPLE)
sys.path.insert(0, str(PLATFORM / "scripts"))
sys.path.insert(0, str(ROOT / "scripts"))
import bump_proxmox as bx  # noqa: E402
from child_env import caller_path, child_env, isolate  # noqa: E402

isolate()  # in-process production code starts its children under the allow-list

WF = ROOT / ".github/workflows/home-bump-proxmox.yml"
HOME, PLAT = "o/homelab-proxmox", "o/homelab-platform"
H1, H2, H3 = "a" * 40, "b" * 40, "f" * 40
P3, P4, P41 = "c" * 64, "d" * 64, "e" * 64
DAY = 86400
MINUTE = 1 / 1440  # in days
NOW = 1_800_000_000
IN_RANGE, NEEDS_NEWER = ">=v0.3.0 <v1.0.0", ">=v0.4.0 <v1.0.0"


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def release(tag, age_days, now=NOW, **extra):
    return {"tag_name": tag, "published_at": iso(now - age_days * DAY), "draft": False, "prerelease": False, **extra}


def caller(called, sha=P3, tag="v0.3.0"):
    return (f"---\nname: {called}\non:\n  workflow_dispatch:\njobs:\n  {called}:\n"
            f"    uses: {PLAT}/.github/workflows/platform-{called}.yml@{sha}  # {tag}\n    secrets: inherit\n")


def home_caller(kind, sha=H1, tag="v0.1.0", psha=P3, ptag="v0.3.0", sep="  "):
    return (f"---\nname: {kind}\non:\n  workflow_dispatch:\njobs:\n  {kind}:\n"
            f"    uses: {HOME}/.github/workflows/home-{kind}.yml@{sha}{sep}# {tag}\n    with:\n"
            f"      platform_repository: {PLAT}\n      platform_ref: {psha}  # {ptag}\n    secrets: inherit\n")


def config_files(**kw):
    return {"deploy.yml": caller("deploy"), "bump-platform.yml": caller("bump-platform"),
            "db-host.yml": home_caller("db-host", **kw), "proxmox-upgrade.yml": home_caller("proxmox-upgrade", **kw),
            "bump-proxmox.yml": home_caller("bump-proxmox", sep=" ", **kw),
            "notes.yml": "---\nname: other\non: push\njobs:\n  a:\n    runs-on: x\n    steps: []\n"}


def write(d, files):
    for name, text in files.items():
        Path(d, name).write_text(text)


def read(d):
    return {p.name: p.read_text() for p in sorted(Path(d).iterdir())}


class PickPlatform(unittest.TestCase):
    def test_the_newest_in_range_and_newer_than_the_pin_whatever_its_age(self):
        releases = [release("v0.3.0", 60), release("v0.4.0", 20), release("v0.4.2", 15), release("v0.4.3", 0),
                    release("v1.0.0", 40), release("v0.5.0", 40, draft=True), "junk", {"tag_name": "v0.4.9"}]
        self.assertEqual(bx.pick_platform(releases, NOW, NEEDS_NEWER, "v0.3.0"), "v0.4.3")
        self.assertEqual(bx.pick_platform(releases, NOW, ">=v0.3.0 <v0.4.0", "v0.2.0"), "v0.3.0")

    def test_none_qualifies(self):
        for releases, spec, current in (([release("v0.4.0", 13, draft=True)], NEEDS_NEWER, "v0.3.0"),
                                        ([release("v0.3.0", 60)], NEEDS_NEWER, "v0.3.0"),
                                        ([release("v0.2.0", 60)], "<v0.3.0", "v0.3.0")):  # never a downgrade
            with self.subTest(releases=releases, spec=spec), self.assertRaisesRegex(bx.BumpError, "no platform release"):
                bx.pick_platform(releases, NOW, spec, current)

    def test_multi_digit_versions_compare_as_numbers(self):
        releases = [release("v0.9.9", 40), release("v0.10.0", 20), release("v0.9.12", 30)]
        self.assertEqual(bx.pick_platform(releases, NOW, ">=v0.10.0 <v1.0.0", "v0.9.12"), "v0.10.0")
        self.assertEqual(bx.pick_platform(releases, NOW, ">=v0.9.0 <v0.10.0", "v0.9.9"), "v0.9.12")
        for spec, tag, want in ((">=v0.9.0 <v0.10.0", "v0.9.12", True), (">=v0.9.0 <v0.10.0", "v0.10.0", False),
                                (">=v0.10.0", "v0.9.99", False), (">=v0.10.0", "v0.10.0", True), ("<v0.10.0", "v0.2.0", True)):
            with self.subTest(spec=spec, tag=tag):
                self.assertIs(bx.cc.in_range(spec, tag), want)

    def test_a_malformed_range_is_an_error(self):
        with self.assertRaisesRegex(bx.BumpError, "platform:"):
            bx.pick_platform([release("v0.4.0", 20)], NOW, "v0.4.0+", "v0.3.0")


class Rewrite(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        write(self.d, config_files())

    def test_home_callers_only_keeping_each_lines_shape(self):
        before = read(self.d)
        self.assertEqual(bx.rewrite(self.d, HOME, H2, "v0.2.0"), (True, H1))
        after = read(self.d)
        want = {n: t.replace(f"@{H1}  # v0.1.0", f"@{H2}  # v0.2.0").replace(f"@{H1} # v0.1.0", f"@{H2} # v0.2.0")
                for n, t in before.items()}
        self.assertEqual(after, want)
        self.assertIn(f"home-bump-proxmox.yml@{H2} # v0.2.0\n", after["bump-proxmox.yml"])
        self.assertEqual([n for n in after if after[n] != before[n]], ["bump-proxmox.yml", "db-host.yml", "proxmox-upgrade.yml"])

    def test_with_the_platform_every_platform_line_moves_too(self):
        before = read(self.d)
        self.assertEqual(bx.rewrite(self.d, HOME, H2, "v0.2.0", (PLAT, P4, "v0.4.0")), (True, H1))
        after = read(self.d)
        want = {n: t.replace(f"@{H1}  # v0.1.0", f"@{H2}  # v0.2.0").replace(f"@{H1} # v0.1.0", f"@{H2} # v0.2.0")
                .replace(f"{P3}  # v0.3.0", f"{P4}  # v0.4.0") for n, t in before.items()}
        self.assertEqual(after, want)
        self.assertIn(f"      platform_ref: {P4}  # v0.4.0\n", after["db-host.yml"])
        self.assertEqual(after["notes.yml"], before["notes.yml"])

    def test_a_line_without_its_tag_comment_gets_one(self):
        write(self.d, {"db-host.yml": home_caller("db-host").replace("  # v0.1.0", "")})
        self.assertEqual(bx.rewrite(self.d, HOME, H2, "v0.2.0"), (True, H1))
        self.assertIn(f"home-db-host.yml@{H2}  # v0.2.0\n", read(self.d)["db-host.yml"])

    def test_up_to_date_and_never_a_downgrade(self):
        bx.rewrite(self.d, HOME, H2, "v0.2.0")
        before = read(self.d)
        self.assertEqual(bx.rewrite(self.d, HOME, H2, "v0.2.0"), (False, H2))
        self.assertEqual(bx.rewrite(self.d, HOME, H1, "v0.1.0"), (False, H2))
        self.assertEqual(read(self.d), before)

    def test_nothing_is_written_unless_every_caller_then_pins_one_release(self):
        cases = {
            "a home caller of another repository": {"db-host.yml": home_caller("db-host").replace(HOME, "o/homelab-edge")},
            "a quoted line the rewrite does not match": {"db-host.yml": home_caller("db-host").replace(
                f"uses: {HOME}/.github/workflows/home-db-host.yml@{H1}", f'uses: "{HOME}/.github/workflows/home-db-host.yml@{H1}"')},
            "no home caller": {n: "---\non: push\njobs: {}\n" for n in ("db-host.yml", "proxmox-upgrade.yml", "bump-proxmox.yml")},
        }
        for label, files in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                write(d, {**config_files(), **files})
                before = read(d)
                with self.assertRaises(bx.BumpError):
                    bx.rewrite(d, HOME, H2, "v0.2.0", (PLAT, P4, "v0.4.0"))
                self.assertEqual(read(d), before)

    def test_inputs_are_checked(self):
        for args, want in (((HOME, "b" * 39, "v0.2.0"), "full commit SHA"), (("o/p/q", H2, "v0.2.0"), "<owner>/<name>"),
                           ((HOME, H2, "0.2.0"), "vX.Y.Z")):
            with self.subTest(args=args), self.assertRaisesRegex(bx.BumpError, want):
                bx.rewrite(self.d, *args)


FAKE_GH = """#!/usr/bin/env python3
import base64, json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
a = sys.argv[1:]
data = json.loads(os.environ["FAKE_DATA"])
if a[:1] == ["api"] and "/releases?per_page=100&page=" in a[1]:
    n = int(a[1].rsplit("=", 1)[1])
    print(json.dumps(data["releases"][a[1].split("/")[1] + "/" + a[1].split("/")[2]][(n - 1) * 100:n * 100]))
elif a[:1] == ["api"] and "/contents/compat.yml?ref=" in a[1]:
    print(json.dumps({"encoding": "base64", "content": base64.b64encode(data["compat"].encode()).decode()}))
elif a[:1] == ["api"] and "/commits/" in a[1]:
    print(data["commits"][a[1].split("/")[1] + "/" + a[1].split("/")[2] + "@" + a[1].rsplit("/", 1)[1]])
elif a[:2] == ["pr", "list"]:
    print(json.dumps(data["prs"].get(a[a.index("--head") + 1], [])))
elif a[:2] == ["pr", "create"]:
    print("https://github.com/owner/config/pull/9")
"""
# Every git command runs for real but a push, which is logged with its URL.
FAKE_GIT = """#!/bin/sh
for a in "$@"; do
  if [ "$a" = push ]; then printf '%s\\n' "$*" >> "$FAKE_PUSH_LOG"; exit 0; fi
done
exec "$REAL_GIT" "$@"
"""
TOKEN = "github_pat_SECRET_VALUE"
COMMITS = {f"{HOME}@v0.3.0": H3, f"{HOME}@v0.2.0": H2, f"{HOME}@v0.1.0": H1, f"{PLAT}@v0.4.0": P4, f"{PLAT}@v0.4.1": P41, f"{PLAT}@v0.3.0": P3}


def red(tag, number=7, state="OPEN", cross=False):
    return {"number": number, "url": f"https://github.com/owner/config/pull/{number}", "title": f"Bump the platform to {tag}",
            "state": state, "isCrossRepository": cross}


class Run(unittest.TestCase):
    def run_bump(self, compat=IN_RANGE, home=None, platform=None, prs=None, token=TOKEN, files=None, compat_text=None, tag=None):
        now = int(time.time())
        # The newest release of each repository is a minute old: the owner's own releases wait out no cooldown.
        data = {"releases": {HOME: home if home is not None else [release("v0.1.0", 60, now), release("v0.2.0", MINUTE, now)],
                             PLAT: platform if platform is not None else [release("v0.3.0", 60, now), release("v0.4.0", MINUTE, now)]},
                "compat": f"---\nplatform: \"{compat}\"\nci_platform: v0.4.0\n" if compat_text is None else compat_text,
                "commits": COMMITS, "prs": prs or {}}
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        repo, bin_ = d / "repo", d / "bin"
        (repo / ".github/workflows").mkdir(parents=True)
        bin_.mkdir()
        write(repo / ".github/workflows", files or config_files())
        env = child_env()
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True)
        (bin_ / "gh").write_text(FAKE_GH)
        (bin_ / "git").write_text(FAKE_GIT)
        (bin_ / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        for f in bin_.iterdir():
            f.chmod(0o755)
        self.log, self.pushes, self.summary = d / "gh.log", d / "push.log", d / "summary"
        for f in (self.log, self.pushes, self.summary):
            f.write_text("")
        env = child_env({"PATH": f"{bin_}:{caller_path()}", "REAL_GIT": shutil.which("git"), "FAKE_LOG": str(self.log),
                         "FAKE_PUSH_LOG": str(self.pushes), "FAKE_DATA": json.dumps(data), "GH_TOKEN": token,
                         "HOME_REPOSITORY": HOME, "GITHUB_REPOSITORY": "owner/config", "GITHUB_STEP_SUMMARY": str(self.summary),
                         "RUNNER_TEMP": str(d), "PLATFORM_INSTANCE_DIR": str(EXAMPLE)})
        self.repo = repo
        named = [] if tag is None else ["--tag", tag]
        r = subprocess.run([sys.executable, str(ROOT / "scripts/bump_proxmox.py"), "--workflows", str(repo / ".github/workflows"),
                            "--now", str(now), *named], cwd=PLATFORM, env=env, capture_output=True, text=True, check=False)
        self.assertNotIn(TOKEN, r.stdout + r.stderr + self.summary.read_text())
        return r

    def calls(self, *prefix):
        return [c for c in (json.loads(line) for line in self.log.read_text().splitlines()) if c[:len(prefix)] == list(prefix)]

    def committed(self):
        out = subprocess.run(["git", "-C", str(self.repo), "show", "--format=%s", "--name-only", "HEAD"], env=child_env(),
                             capture_output=True, text=True, check=True).stdout.split("\n")
        return out[0], sorted(f for f in out[1:] if f)

    def workflows(self):
        return read(self.repo / ".github/workflows")

    def assert_nothing_proposed(self, r, said):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(said, r.stdout)
        self.assertIn(said, self.summary.read_text())
        self.assertEqual(self.pushes.read_text(), "")
        self.assertEqual((self.calls("pr", "create"), self.calls("pr", "close")), ([], []))
        self.assertEqual(self.workflows(), config_files())

    def test_no_token_stops_before_any_call(self):
        r = self.run_bump(token="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("PLATFORM_BUMP_TOKEN", r.stdout)
        self.assertEqual((self.calls(), self.pushes.read_text()), ([], ""))

    def test_no_published_release_proposes_nothing(self):
        for home in ([release("v0.2.0", 20, int(time.time()), draft=True)], []):
            with self.subTest(home=home):
                r = self.run_bump(home=home)
                self.assert_nothing_proposed(r, "homelab-proxmox has no published release")

    def test_a_named_release_is_pinned_though_a_newer_one_is_out(self):
        now = int(time.time())  # the scheduled run pins v0.3.0
        r = self.run_bump(tag="v0.2.0", home=[release("v0.1.0", 60, now), release("v0.2.0", 20, now), release("v0.3.0", 3, now)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (create,) = self.calls("pr", "create")
        self.assertEqual(create[create.index("--title") + 1], "Bump homelab-proxmox to v0.2.0")
        self.assertEqual(self.committed()[0], "Bump homelab-proxmox to v0.2.0")
        after = self.workflows()
        for name in ("bump-proxmox.yml", "db-host.yml", "proxmox-upgrade.yml"):
            self.assertIn(f"@{H2}", after[name])
            self.assertNotIn(H1, after[name])
        self.assertIn(f"platform_ref: {P3}  # v0.3.0\n", after["db-host.yml"])
        self.assertEqual([c[1] for c in self.calls("api") if "/contents/compat.yml" in c[1]], [f"repos/{HOME}/contents/compat.yml?ref={H2}"])

    def test_an_empty_tag_is_the_scheduled_choice_the_newest_release_a_minute_old(self):
        r = self.run_bump(tag="")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (create,) = self.calls("pr", "create")
        self.assertEqual(create[create.index("--title") + 1], "Bump homelab-proxmox to v0.2.0")

    def test_a_named_release_older_than_the_pin_is_never_a_downgrade(self):
        r = self.run_bump(tag="v0.1.0", files=config_files(sha=H2, tag="v0.2.0"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("already pin", r.stdout)
        self.assertEqual((self.pushes.read_text(), self.calls("pr", "create")), ("", []))
        self.assertEqual(self.workflows(), config_files(sha=H2, tag="v0.2.0"))

    def test_a_named_release_that_is_not_published_proposes_nothing(self):
        now = int(time.time())
        for label, home in (("unknown", None), ("draft", [release("v0.1.0", 60, now), release("v0.9.0", 1, now, draft=True)]),
                            ("prerelease", [release("v0.1.0", 60, now), release("v0.9.0", 1, now, prerelease=True)])):
            with self.subTest(case=label):
                r = self.run_bump(tag="v0.9.0", home=home)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("v0.9.0 is not a published release of homelab-proxmox; nothing proposed", r.stdout)
                self.assertEqual((self.pushes.read_text(), self.calls("pr")), ("", []))
                self.assertEqual(self.workflows(), config_files())

    def test_a_tag_that_is_not_a_version_stops_before_any_call(self):
        for tag in ("0.3.0", "v0.3", "main", "v0.3.0 --x", "v0.3.0\nv0.2.0"):
            with self.subTest(tag=tag):
                r = self.run_bump(tag=tag)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("tag is not vX.Y.Z; nothing proposed", r.stdout)
                self.assertEqual((self.calls(), self.pushes.read_text()), ([], ""))

    def test_a_named_release_still_waits_for_a_platform_release_inside_its_range(self):
        r = self.run_bump(tag="v0.2.0", compat=NEEDS_NEWER, platform=[release("v0.3.0", 60, int(time.time()))])
        self.assert_nothing_proposed(r, "waits")
        self.assertIn("homelab-proxmox v0.2.0 needs the platform", r.stdout)

    def test_a_named_release_past_the_first_hundred_is_still_found(self):
        now = int(time.time())
        r = self.run_bump(tag="v0.2.0", home=[release(f"v0.3.{i}", 1, now) for i in range(100)] + [release("v0.2.0", 20, now),
                                                                                                    release("v0.1.0", 60, now)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.calls("pr", "create")), 1, r.stdout)
        self.assertEqual([c[1] for c in self.calls("api") if "/releases?" in c[1]],
                         [f"repos/{HOME}/releases?per_page=100&page={n}" for n in (1, 2)])

    def test_compatible_moves_the_home_callers_only(self):
        r = self.run_bump(prs={"bump/platform": [red("v0.4.0")]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (push,) = self.pushes.read_text().splitlines()
        self.assertIn(f"push --force https://x-access-token:{TOKEN}@github.com/owner/config.git HEAD:refs/heads/bump/proxmox", push)
        (create,) = self.calls("pr", "create")
        self.assertEqual(create[create.index("--title") + 1], "Bump homelab-proxmox to v0.2.0")
        self.assertEqual(self.committed(), ("Bump homelab-proxmox to v0.2.0", [f".github/workflows/{n}" for n in
                                                                                 ("bump-proxmox.yml", "db-host.yml", "proxmox-upgrade.yml")]))
        after = self.workflows()
        self.assertIn(f"home-db-host.yml@{H2}  # v0.2.0\n", after["db-host.yml"])
        self.assertIn(f"platform_ref: {P3}  # v0.3.0\n", after["db-host.yml"])
        self.assertEqual(after["deploy.yml"], config_files()["deploy.yml"])
        self.assertEqual(self.calls("pr", "close"), [])
        self.assertIn("Opened https://github.com/owner/config/pull/9", self.summary.read_text())

    def test_incompatible_with_an_eligible_platform_moves_both_and_closes_the_red_pr(self):
        r = self.run_bump(compat=NEEDS_NEWER, prs={"bump/platform": [red("v0.4.0"), red("v0.3.5", 5, "CLOSED")]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.pushes.read_text().splitlines()), 1)
        title = "Bump homelab-proxmox to v0.2.0 and the platform to v0.4.0"
        (create,) = self.calls("pr", "create")
        self.assertEqual(create[create.index("--title") + 1], title)
        self.assertEqual(self.committed(), (title, [f".github/workflows/{n}" for n in
                                                   ("bump-platform.yml", "bump-proxmox.yml", "db-host.yml", "deploy.yml",
                                                    "proxmox-upgrade.yml")]))
        before, after = config_files(), self.workflows()
        for n, t in before.items():
            self.assertEqual(after[n], t.replace(f"@{H1}  # v0.1.0", f"@{H2}  # v0.2.0").replace(f"@{H1} # v0.1.0", f"@{H2} # v0.2.0")
                             .replace(f"{P3}  # v0.3.0", f"{P4}  # v0.4.0"), n)
        self.assertIn(f"      platform_ref: {P4}  # v0.4.0\n", after["proxmox-upgrade.yml"])
        (close,) = self.calls("pr", "close")
        self.assertEqual(close[2], "7")
        comment = close[close.index("--comment") + 1]
        self.assertIn("https://github.com/owner/config/pull/9", comment)
        self.assertIn("v0.4.0", comment)

    def test_a_red_pr_newer_than_the_combined_one_stays_open(self):
        now = int(time.time())  # v1.0.0 is outside the range: v0.4.0 is pinned
        r = self.run_bump(compat=NEEDS_NEWER, prs={"bump/platform": [red("v1.0.0")]},
                          platform=[release("v0.3.0", 60, now), release("v0.4.0", MINUTE, now), release("v1.0.0", MINUTE, now)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (create,) = self.calls("pr", "create")
        self.assertEqual(create[create.index("--title") + 1], "Bump homelab-proxmox to v0.2.0 and the platform to v0.4.0")
        self.assertEqual(self.calls("pr", "close"), [])
        self.assertIn("v1.0.0", self.summary.read_text())

    def test_a_fork_or_unrecognised_pr_on_the_platform_branch_is_left_alone(self):
        prs = {"bump/platform": [red("v0.4.0", cross=True), {**red("v0.4.0", 8), "title": "Something else"}]}
        r = self.run_bump(compat=NEEDS_NEWER, prs=prs)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls("pr", "close"), [])

    def test_incompatible_without_an_eligible_platform_proposes_nothing(self):
        now = int(time.time())
        r = self.run_bump(compat=NEEDS_NEWER, platform=[release("v0.3.0", 60, now), release("v0.4.0", 13, now, draft=True)],
                          prs={"bump/platform": [red("v0.4.0")]})
        self.assert_nothing_proposed(r, "waits")
        self.assertIn(NEEDS_NEWER, r.stdout)

    def test_up_to_date_or_already_proposed_or_rejected_pushes_nothing(self):
        title = "Bump homelab-proxmox to v0.2.0"
        mine = {"number": 3, "url": "https://github.com/owner/config/pull/3", "title": title, "isCrossRepository": False}
        for label, kwargs, said in (
                ("up to date", {"files": config_files(sha=H2, tag="v0.2.0")}, "already pin"),
                ("open", {"prs": {"bump/proxmox": [{**mine, "state": "OPEN"}]}}, "already proposed"),
                ("rejected", {"prs": {"bump/proxmox": [{**mine, "state": "CLOSED"}]}}, "not proposed again")):
            with self.subTest(case=label):
                r = self.run_bump(**kwargs)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(said, r.stdout)
                self.assertEqual(self.pushes.read_text(), "")
                self.assertEqual(self.calls("pr", "create"), [])

    def test_an_already_proposed_combined_pr_still_closes_a_red_pr(self):
        mine = {"number": 3, "url": "https://github.com/owner/config/pull/3", "isCrossRepository": False, "state": "OPEN",
                "title": "Bump homelab-proxmox to v0.2.0 and the platform to v0.4.0"}
        r = self.run_bump(compat=NEEDS_NEWER, prs={"bump/proxmox": [mine], "bump/platform": [red("v0.4.0")]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (close,) = self.calls("pr", "close")
        self.assertIn("https://github.com/owner/config/pull/3", close[close.index("--comment") + 1])

    def test_a_different_open_proposal_is_rebuilt_and_retitled(self):
        old = {"number": 3, "url": "https://github.com/owner/config/pull/3", "isCrossRepository": False, "state": "OPEN",
               "title": "Bump homelab-proxmox to v0.1.5"}
        r = self.run_bump(prs={"bump/proxmox": [old]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.pushes.read_text().splitlines()), 1)
        (patch,) = self.calls("api", "-X", "PATCH")
        self.assertEqual(patch[3], "repos/owner/config/pulls/3")
        self.assertIn("title=Bump homelab-proxmox to v0.2.0", patch)
        self.assertEqual(self.calls("pr", "create"), [])

    def test_compat_is_read_at_the_commit_the_tag_resolved_to(self):
        r = self.run_bump()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        reads = [c for c in self.calls("api") if "/contents/compat.yml" in c[1]]
        self.assertEqual(reads, [["api", f"repos/{HOME}/contents/compat.yml?ref={H2}"]])

    def test_a_compat_that_is_not_a_mapping_proposes_nothing(self):
        for text, said in (("just text\n", "not a mapping"), ("- platform: x\n", "not a mapping"), ("", "not a mapping"),
                           ("{unclosed", "unreadable")):
            with self.subTest(text=text):
                r = self.run_bump(compat_text=text)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"compat.yml is {said}; nothing proposed", r.stdout)
                self.assertNotIn("Traceback", r.stdout + r.stderr)
                self.assertEqual(self.pushes.read_text(), "")

    def test_a_caller_problem_proposes_nothing(self):
        files = {**config_files(), "db-host.yml": home_caller("db-host").replace(HOME, "o/homelab-edge")}
        r = self.run_bump(files=files)
        self.assertEqual(r.returncode, 1)
        self.assertIn("nothing proposed", r.stdout)
        self.assertEqual(self.pushes.read_text(), "")


class Workflow(unittest.TestCase):
    def setUp(self):
        self.doc = yaml.safe_load(WF.read_text())
        self.job = self.doc["jobs"]["bump"]

    def test_only_main_in_the_platform_bump_environment_reads_the_token(self):
        self.assertEqual(set(self.doc[True]), {"workflow_call"})
        inputs = self.doc[True]["workflow_call"]["inputs"]
        self.assertEqual({k: (v["type"], v.get("required", False), v.get("default")) for k, v in inputs.items()},
                         {"instance_path": ("string", False, "."), "tag": ("string", False, ""),
                          "platform_repository": ("string", True, None), "platform_ref": ("string", True, None),
                          "allowed_refs": ("string", False, "refs/heads/main")})
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertEqual(list(self.doc["jobs"]), ["ref", "bump"])  # ref: scripts/home-callers-test.py AllowedRefs
        self.assertEqual((self.job["needs"], self.job["if"], self.job["environment"]), ("ref", "github.ref == 'refs/heads/main'", "platform-bump"))
        self.assertNotIn("permissions", self.job)  # every write is the token's, none the workflow token's
        text = WF.read_text()
        self.assertEqual(text.count("secrets."), 1)
        (step,) = [s for s in self.job["steps"] if "secrets." in yaml.safe_dump(s)]
        self.assertEqual(step["run"],
                         'python3 ../home/scripts/bump_proxmox.py --workflows ../.github/workflows --now "$(date +%s)" --tag "$TAG"')
        self.assertEqual(step["env"]["TAG"], "${{ inputs.tag }}")
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ secrets.PLATFORM_BUMP_TOKEN }}")
        self.assertEqual(step["env"]["HOME_REPOSITORY"], "${{ job.workflow_repository || github.repository }}")
        self.assertEqual(step["env"]["GH_REPO"], "${{ github.repository }}")

    def test_three_trees_and_inputs_reach_shells_only_through_env(self):
        steps = self.job["steps"]
        checkouts = [steps[i]["uses"] for i in (0, 1, 3)]
        self.assertEqual(len(set(checkouts)), 1, checkouts)
        self.assertRegex(checkouts[0], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertEqual(steps[1]["with"], {"repository": "${{ job.workflow_repository || github.repository }}",
                                            "ref": "${{ job.workflow_sha || 'unresolved-home-commit' }}", "path": "home",
                                            "persist-credentials": False})
        self.assertEqual(steps[3]["with"], {"repository": "${{ inputs.platform_repository }}", "ref": "${{ inputs.platform_ref }}",
                                            "path": "platform", "persist-credentials": False})
        self.assertEqual(steps[0]["with"], {"persist-credentials": False})
        self.assertEqual(self.job["defaults"], {"run": {"working-directory": "platform", "shell": "bash"}})
        self.assertEqual(self.job["env"], {"PLATFORM_INSTANCE_DIR": "../${{ inputs.instance_path }}"})
        for s in steps:
            self.assertNotIn("${{", s.get("run", ""))


if __name__ == "__main__":
    unittest.main()
