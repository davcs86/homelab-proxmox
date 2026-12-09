#!/usr/bin/env python3
"""compat-check.py <config-dir> <compat.yml> <platform-dir>: what home-check runs on a config repository.

The config's caller workflows pass the platform's check_instance caller rule (imported from <platform-dir>, the
checkout at the pinned commit), and their platform pin, a commit, carries a `# vX.Y.Z` comment on its `uses:` line (the
shape bump-platform writes) that is the tag <platform-dir> gives that commit, inside compat.yml's `platform:` range.
Every nodes/*.yml validates against schemas/site.schema.json. Exit 0, or 1 naming each file and problem."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "schemas/site.schema.json"
TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+?)(?:\s+#\s*(.*?))?\s*$")
BOUND = re.compile(r"(>=|<=|>|<|==)(v[0-9]+\.[0-9]+\.[0-9]+)")
OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, "<": lambda a, b: a < b,
       "==": lambda a, b: a == b}


def version(tag):
    return tuple(int(n) for n in TAG.fullmatch(tag).groups())


def platform_pin(check_instance, workflows):
    """(problems, (where, repository, commit, tag) or None) of the platform callers in workflows."""
    problems, summary = check_instance.caller_pins(workflows) if workflows.is_dir() else ([], None)
    if problems:
        return problems, None
    lines = []
    for f in sorted(p for p in workflows.glob("*.y*ml") if p.is_file()) if summary else []:
        for n, line in enumerate(f.read_text().splitlines(), 1):
            m = USES.match(line)
            call = m and check_instance.REMOTE_CALL.match(m[1])
            if call and not call[2].startswith(check_instance.HOME):
                lines.append((f"{f.name}:{n}", call[1], call[3], m[2] or ""))
    if not lines:
        return [f"{workflows}: no caller pins a platform workflow by commit"], None
    for where, _, _, comment in lines:
        if not TAG.fullmatch(comment):
            problems.append(f"{where}: the platform pin has no `# vX.Y.Z` comment naming its release")
    tags = sorted({c for *_, c in lines})
    if not problems and len(tags) > 1:
        problems.append("the platform pins name more than one release: " + ", ".join(tags))
    return problems, (None if problems else (lines[0][0], lines[0][1], lines[0][2], tags[0]))


def tag_problems(platform, where, repository, commit, tag):
    r = subprocess.run(["git", "-C", str(platform), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
                       capture_output=True, text=True, check=False)
    tagged = r.stdout.strip() if r.returncode == 0 else ""
    if tagged != commit:
        return [f"{where}: the platform pin {repository}@{commit} is commented {tag}, but {tag} is "
                + (f"{tagged}" if tagged else "not a tag of the platform checkout")]
    return []


def range_problems(compat, where, tag):
    spec = (yaml.safe_load(Path(compat).read_text()) or {}).get("platform")
    bounds = [BOUND.fullmatch(b) for b in spec.split()] if isinstance(spec, str) else []
    if not bounds or not all(bounds):
        return [f"{compat}: platform: is not a space-separated list of <op>vX.Y.Z (op: >= > <= < ==)"]
    if not all(OPS[b[1]](version(tag), version(b[2])) for b in bounds):
        return [f"{where}: the platform pin is {tag}, outside {spec} ({compat} platform:)"]
    return []


def site_problems(config):
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    files = sorted((config / "nodes").glob("*.yml"))
    problems = []
    for f in files:
        name = f"nodes/{f.name}"
        try:
            doc = yaml.safe_load(f.read_text())
        except yaml.YAMLError as e:
            problems.append(f"{name}: not YAML ({e.__class__.__name__})")
            continue
        for e in sorted(validator.iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path]):
            problems.append(f"{name}: {'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}")
    return problems, files


def main(argv):
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    config, compat, platform = (Path(a).resolve() for a in argv)
    os.environ["PLATFORM_INSTANCE_DIR"] = str(config)  # check_instance loads the instance when imported
    sys.path.insert(0, str(platform / "scripts"))
    import check_instance

    problems, pin = platform_pin(check_instance, config / ".github" / "workflows")
    if pin:
        found = tag_problems(platform, *pin)
        problems += found or range_problems(compat, pin[0], pin[3])
    found, files = site_problems(config)
    problems += found
    for p in problems:
        print(p)
    if problems:
        return 1
    print(f"compat: the platform pin {pin[1]}@{pin[2]} is {pin[3]}, inside compat.yml's range; "
          f"{len(files)} site file(s) valid: {', '.join(f'nodes/{f.name}' for f in files) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
