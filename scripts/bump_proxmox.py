#!/usr/bin/env python3
"""Moves a config repository's home callers to one homelab-proxmox release in one PR, with its platform callers when that
release's compat.yml excludes the platform pin; run by home-bump-proxmox.yml from the platform's root.

  bump_proxmox.py --workflows <dir> --now <unix> [--tag vX.Y.Z]
      env: GH_TOKEN (may push workflow files), HOME_REPOSITORY, GITHUB_REPOSITORY, GITHUB_STEP_SUMMARY, RUNNER_TEMP, and
      PLATFORM_INSTANCE_DIR (the platform's check_instance loads the instance)

The release is the one --tag names, else the newest one COOLDOWN_DAYS old; a platform it needs is the newest release in
its range that old and newer than the pin, else nothing is proposed. A combined PR closes an open bump-platform PR whose
tag it pins or passes.
Exit 0 having proposed or found nothing to propose; 1 naming the problem, nothing proposed."""
import argparse
import base64
import binascii
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT.parent / "platform"  # the platform checkout beside this one (three-tree layout)
sys.path.insert(0, str(PLATFORM / "scripts"))
import bump_platform as bp  # noqa: E402
import check_instance  # noqa: E402

_spec = importlib.util.spec_from_file_location("compat_check", ROOT / "scripts/compat-check.py")
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)

BumpError = bp.BumpError
BRANCH = "bump/proxmox"
PLATFORM_BRANCH = "bump/platform"  # bump-platform.sh's branch, and below its PR title
PLATFORM_TITLE = re.compile(r"Bump the platform to (v[0-9]+\.[0-9]+\.[0-9]+)")


def _home_uses(repository):
    return re.compile(rf"^(\s*uses:\s*){re.escape(repository)}(/\.github/workflows/home-[\w.-]+\.yml)@([0-9a-f]+)"
                      r"(?:([ \t]+)#[ \t]*([^\n]*?))?[ \t]*$", re.M)


def pick_platform(releases, now, spec, current):
    """The newest platform release COOLDOWN_DAYS old inside spec and newer than current (never a downgrade)."""
    if cc.in_range(spec, current) is None:
        raise BumpError(f"compat.yml's platform: {spec!r} is not a list of <op>vX.Y.Z")
    wanted = [r for r in releases if isinstance(r, dict) and isinstance(r.get("tag_name"), str) and bp.TAG.fullmatch(r["tag_name"])
              and cc.in_range(spec, r["tag_name"]) and cc.version(r["tag_name"]) > cc.version(current)]
    tag = bp.pick(wanted, now)
    if tag is None:
        raise BumpError(f"no platform release inside {spec} and newer than {current} is {bp.COOLDOWN_DAYS} days old yet")
    return tag


def home_pins(texts, repository):
    """(commits, tags) the home callers of repository pin across texts; a tag only where its line carries one."""
    found = [m for t in texts for m in _home_uses(repository).finditer(t)]
    return sorted({m[3] for m in found}), sorted({m[5] for m in found if m[5] and bp.TAG.fullmatch(m[5])}, key=cc.version)


def rewrite(workflows, repository, commit, tag, platform=None):
    """(changed, previous home commit): every home caller of repository moves to commit, each line keeping its shape, and with
    platform=(repository, commit, tag) every platform line as bump_platform moves it; nothing is written unless check_instance's
    caller rule then holds."""
    if not bp.REPOSITORY.fullmatch(repository):
        raise BumpError("repository is not <owner>/<name>")
    if not bp.COMMIT.fullmatch(commit):
        raise BumpError("commit is not a full commit SHA")
    if not bp.TAG.fullmatch(tag):
        raise BumpError("tag is not vX.Y.Z")
    workflows = Path(workflows)
    problems, _ = check_instance.caller_pins(workflows)
    if problems:
        raise BumpError("the callers fail check-instance before the bump: " + "; ".join(problems))
    files = sorted(p for p in workflows.glob("*.y*ml") if p.is_file())
    before = {p.name: p.read_text() for p in files}
    previous, tags = home_pins(before.values(), repository)
    if len(previous) != 1:
        raise BumpError(f"no caller calls {repository}'s home workflows")
    if any(cc.version(t) > cc.version(tag) for t in tags):  # never a downgrade: a newer release was pinned by hand
        return False, previous[0]
    with tempfile.TemporaryDirectory() as d:
        for name, text in before.items():
            Path(d, name).write_text(_home_uses(repository).sub(lambda m: f"{m[1]}{repository}{m[2]}@{commit}{m[4] or '  '}# {tag}", text))
        if platform:
            bp.rewrite(d, *platform)
        problems, _ = check_instance.caller_pins(d)
        after = {name: Path(d, name).read_text() for name in before}
    if problems:
        raise BumpError("the bumped callers would fail check-instance: " + "; ".join(problems))
    if home_pins(after.values(), repository)[0] != [commit]:
        raise BumpError(f"a home caller of {repository} was not moved to {commit}")
    for p in files:
        if after[p.name] != before[p.name]:
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(after[p.name])
            shutil.copymode(p, tmp)
            tmp.replace(p)
    return after != before, previous[0]


def _gh(*args):
    # The step's own environment, as bump-platform.sh's gh gets it: importing check_instance isolates children by default.
    r = subprocess.run(["gh", *args], env=dict(os.environ), capture_output=True, text=True, check=False)
    if r.returncode:
        raise BumpError(f"gh {' '.join(args[:2])} failed: {r.stderr.strip()}")
    return r.stdout


def _gh_json(*args):
    try:
        return json.loads(_gh(*args))
    except json.JSONDecodeError:
        raise BumpError(f"gh {' '.join(args[:2])} did not answer JSON") from None


def _releases(repository):
    """Every release, page by page: with over 100 younger than the cooldown, the one to pin is not on the first page."""
    found, page = [], 1
    while True:
        batch = _gh_json("api", f"repos/{repository}/releases?per_page=100&page={page}")
        if not isinstance(batch, list):
            return found
        found += batch
        if len(batch) < 100:
            return found
        page += 1


def _git(root, what, *args):
    r = subprocess.run(["git", "-C", str(root), *args], env=dict(os.environ), capture_output=True, text=True, check=False)
    if r.returncode:  # never the arguments: a push carries the token (main masks it in stderr too)
        raise BumpError(f"git could not {what}: {r.stderr.strip()}")
    return r.stdout


def _say(text):
    print(text)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        f.write(text + "\n")


def _commit_of(repository, tag):
    sha = _gh("api", f"repos/{repository}/commits/{tag}", "--jq", ".sha").strip()
    if not bp.COMMIT.fullmatch(sha):
        raise BumpError(f"{repository} {tag} did not resolve to a full commit SHA")
    return sha


def _close_passed(url, home, tag, ptag):
    """Closes each open bump-platform PR pinning ptag or older; closed, bump-platform never proposes its tag again."""
    for pr in _gh_json("pr", "list", "--head", PLATFORM_BRANCH, "--state", "open", "--limit", "200",
                       "--json", "state,number,url,title,isCrossRepository"):
        m = PLATFORM_TITLE.fullmatch(str(pr.get("title", "")))
        if pr.get("isCrossRepository") is not False or pr.get("state") != "OPEN" or not m:
            continue
        if cc.version(m[1]) <= cc.version(ptag):
            _gh("pr", "close", str(pr["number"]), "--comment",
                f"Superseded by {url}, which pins the platform at {ptag} together with {home} {tag}, a release that needs it.")
            _say(f"Closed {pr['url']} ({m[1]}): {url} pins the platform at {ptag}.")
        else:
            _say(f"Left {pr['url']} open: it pins the platform at {m[1]}, newer than {ptag}.")


def run(workflows, now, named=""):
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        raise BumpError("set the PLATFORM_BUMP_TOKEN secret in the platform-bump environment")
    if named and not bp.TAG.fullmatch(named):
        raise BumpError("tag is not vX.Y.Z")
    home, target = os.environ.get("HOME_REPOSITORY", ""), os.environ.get("GITHUB_REPOSITORY", "")
    for name, value in (("HOME_REPOSITORY", home), ("GITHUB_REPOSITORY", target)):
        if not bp.REPOSITORY.fullmatch(value):
            raise BumpError(f"{name} is not <owner>/<name>")
    workflows = Path(workflows).resolve()
    problems, pin = cc.platform_pin(check_instance, workflows)
    if problems:
        raise BumpError("the callers fail check-instance: " + "; ".join(problems))
    _, prepo, _, ptag_now = pin

    try:
        tag = bp.pick(_releases(home), now, named)
    except BumpError:
        raise BumpError(f"{named} is not a published release of {home.split('/')[1]}") from None
    if tag is None:
        _say(f"Nothing proposed: no {home.split('/')[1]} release is {bp.COOLDOWN_DAYS} days old yet.")
        return 0
    _, tags = home_pins([p.read_text() for p in workflows.glob("*.y*ml") if p.is_file()], home)
    if any(cc.version(t) >= cc.version(tag) for t in tags):
        _say(f"The home callers already pin {home} {tag} or a newer release.")
        return 0
    commit = _commit_of(home, tag)
    compat = _gh_json("api", f"repos/{home}/contents/compat.yml?ref={commit}")  # the commit pinned, not a movable tag
    try:
        doc = yaml.safe_load(base64.b64decode(compat["content"]))
    except (KeyError, TypeError, binascii.Error, yaml.YAMLError):
        raise BumpError(f"{home} {tag}'s compat.yml is unreadable") from None
    if not isinstance(doc, dict):
        raise BumpError(f"{home} {tag}'s compat.yml is not a mapping")
    spec = doc.get("platform")
    inside = cc.in_range(spec, ptag_now)
    if inside is None:
        raise BumpError(f"{home} {tag}'s compat.yml platform: is not a list of <op>vX.Y.Z")
    platform = None
    if not inside:
        try:
            ptag = pick_platform(_releases(prepo), now, spec, ptag_now)
        except BumpError as e:
            _say(f"{home} {tag} needs the platform inside {spec}, not {ptag_now}, and waits: {e}; nothing proposed.")
            return 0
        platform = (prepo, _commit_of(prepo, ptag), ptag)

    changed, previous = rewrite(workflows, home, commit, tag, platform)
    if not changed:
        _say(f"The home callers already pin {home} {tag} or a newer release.")
        return 0
    title = f"Bump {home.split('/')[1]} to {tag}" + (f" and the platform to {platform[2]}" if platform else "")
    prs = [p for p in _gh_json("pr", "list", "--head", BRANCH, "--state", "all", "--limit", "200",
                               "--json", "state,number,url,title,isCrossRepository") if p.get("isCrossRepository") is False]
    mine = next((p for p in prs if p.get("state") == "OPEN"), None)
    rejected = next((p for p in prs if p.get("state") == "CLOSED" and p.get("title") == title), None)
    if mine and mine.get("title") == title:
        _say(f"{title} is already proposed: {mine['url']}")
        if platform:
            _close_passed(mine["url"], home, tag, platform[2])
        return 0
    if rejected:
        print(f"::warning::{title} was rejected (PR closed without merging: {rejected['url']}); not proposed again.")
        _say(f"{title} was rejected (PR closed without merging: {rejected['url']}); not proposed again.")
        return 0

    root = Path(_git(workflows, "find the repository", "rev-parse", "--show-toplevel").strip())
    _git(root, "create the branch", "checkout", "-B", BRANCH)
    _git(root, "stage the callers", "add", "--", ".github/workflows")
    _git(root, "commit", "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
         "commit", "-m", title)
    # One branch, rebuilt from main each time: the force push is what lets an open PR be reused.
    _git(root, "push the branch", "push", "--force", f"https://x-access-token:{token}@github.com/{target}.git", f"HEAD:refs/heads/{BRANCH}")
    body = [f"Previous: `{previous}`", f"New: `{commit}` ({tag}): https://github.com/{home}/releases/tag/{tag}", ""]
    if platform:
        body += [f"{tag} supports the platform at `{spec}`, not the pinned {ptag_now}: the platform moves to `{platform[1]}` "
                 f"({platform[2]}): https://github.com/{prepo}/releases/tag/{platform[2]}", "",
                 "Every caller moves together, the home callers' `platform_ref` included."]
    else:
        body += ["Every home caller moves together."]
    body += ["Merging deploys nothing. This branch is rebuilt by the bump-proxmox workflow; commits added to it by hand are lost."]
    body_file = Path(os.environ["RUNNER_TEMP"], "bump-proxmox-body.md")
    body_file.write_text("\n".join(body) + "\n")
    if mine:
        _gh("api", "-X", "PATCH", f"repos/{target}/pulls/{mine['number']}", "-f", f"title={title}", "-F", f"body=@{body_file}")
        url, verb = mine["url"], "Updated"
    else:
        url, verb = _gh("pr", "create", "--base", "main", "--head", BRANCH, "--title", title, "--body-file", str(body_file)).strip(), "Opened"
    _say(f"{verb} {url}")
    if platform:
        _close_passed(url, home, tag, platform[2])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workflows", required=True)
    parser.add_argument("--now", type=int, required=True)
    parser.add_argument("--tag", default="")
    args = parser.parse_args(argv)
    try:
        return run(args.workflows, args.now, args.tag)
    except BumpError as e:
        text = str(e).replace(os.environ["GH_TOKEN"], "***") if os.environ.get("GH_TOKEN") else str(e)
        print(f"::error::{text}; nothing proposed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
