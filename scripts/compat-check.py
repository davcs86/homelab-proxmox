#!/usr/bin/env python3
"""compat-check.py <config-dir> <compat.yml> <platform-dir>: what home-check runs on a config repository.

The config's caller workflows pass the platform's check_instance caller rule (imported from <platform-dir>, the
checkout at the pinned commit), and their platform pin, a commit, carries a `# vX.Y.Z` comment on its `uses:` line (the
shape bump-platform writes) that is the tag <platform-dir> gives that commit, inside compat.yml's `platform:` range.
<platform-dir> is checked out at the pinned commit. nodes/ holds only <site>.yml files, each valid against
schemas/site.schema.json and consistent with itself (unique names and VMIDs, members, templates, images).
compat-check.py --sites <config-dir>: the site files only (the Terraform jobs, before any secret).
compat-check.py --newest '<range>': of the tags on stdin, prints the highest vX.Y.Z inside the range (platform-drift).
Exit 0, or 1 naming each file and problem."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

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


def head_problems(platform, where, repository, commit):
    r = subprocess.run(["git", "-C", str(platform), "rev-parse", "--verify", "--quiet", "HEAD"],
                       capture_output=True, text=True, check=False)
    head = r.stdout.strip() if r.returncode == 0 else "no commit"
    if head != commit:
        return [f"{where}: the platform checkout is at {head}, not at the pinned {repository}@{commit}"]
    return []


def tag_problems(platform, where, repository, commit, tag):
    r = subprocess.run(["git", "-C", str(platform), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
                       capture_output=True, text=True, check=False)
    tagged = r.stdout.strip() if r.returncode == 0 else ""
    if tagged != commit:
        return [f"{where}: the platform pin {repository}@{commit} is commented {tag}, but {tag} is "
                + (f"{tagged}" if tagged else "not a tag of the platform checkout")]
    return []


def in_range(spec, tag):
    """Whether tag is inside spec (compat.yml's `platform:`); None when spec is not a list of <op>vX.Y.Z."""
    bounds = [BOUND.fullmatch(b) for b in spec.split()] if isinstance(spec, str) else []
    if not bounds or not all(bounds):
        return None
    return all(OPS[b[1]](version(tag), version(b[2])) for b in bounds)


def newest(spec, tags):
    """The highest vX.Y.Z of tags inside spec, or None when there is none or spec is not a range."""
    inside = [t for t in tags if TAG.fullmatch(t) and in_range(spec, t)]
    return max(inside, key=version) if inside else None


def range_problems(compat, where, tag):
    import yaml
    spec = (yaml.safe_load(Path(compat).read_text()) or {}).get("platform")
    inside = in_range(spec, tag)
    if inside is None:
        return [f"{compat}: platform: is not a space-separated list of <op>vX.Y.Z (op: >= > <= < ==)"]
    if not inside:
        return [f"{where}: the platform pin is {tag}, outside {spec} ({compat} platform:)"]
    return []


def duplicates(items, key):
    """(index, value) of each item whose key repeats an earlier item's."""
    seen, out = set(), []
    for i, item in enumerate(items):
        if item[key] in seen:
            out.append((i, item[key]))
        seen.add(item[key])
    return out


def host_path_problems(doc):
    """A dir storage's path and a bind mount's host path are one of data_roots or under it; an nfs path is /mnt/pve/<id>.
    No root or such path is on the schema's path_floor, under it, or an ancestor of an entry (/var holds /var/lib/homelab)."""
    floor = json.loads(SCHEMA.read_text())["$defs"]["path_floor"]["enum"]

    def on_floor(path):
        return path == "/" or any(path == f or path.startswith(f + "/") or f.startswith(path + "/") for f in floor)

    problems = [(f"data_roots/{i}", f"{r!r} is on the path floor, under it, or above an entry")
                for i, r in enumerate(doc.get("data_roots", [])) if on_floor(r)]
    roots = [r for r in doc.get("data_roots", []) if not on_floor(r)]

    def outside(path):
        return on_floor(path) or not any(path == r or path.startswith(r + "/") for r in roots)

    for i, s in enumerate(doc["storage"]):
        if s["type"] == "dir" and "path" in s and outside(s["path"]):
            problems.append((f"storage/{i}/path", f"{s['path']!r} is not under one of data_roots"))
        if s["type"] == "nfs" and s.get("path", f"/mnt/pve/{s['storage']}") != f"/mnt/pve/{s['storage']}":
            problems.append((f"storage/{i}/path", f"{s['path']!r} is not /mnt/pve/{s['storage']}, the storage's own mount"))
    for i, g in enumerate(doc["guests"]):
        for j, item in enumerate(g.get("root_only", [])):
            if item.startswith("bind:") and outside(item.split(":")[1]):
                problems.append((f"guests/{i}/root_only/{j}", f"{item.split(':')[1]!r} is not under one of data_roots"))
    return problems


def exists(guest):
    """Whether the guest holds memory on its node: every entry but one set down (deleted)."""
    return guest.get("state") != "down"


def budget_problems(doc):
    """Σ memory of every guest that exists + the ARC cap + the reserve + shared GPU memory fits the node's MemTotal."""
    nodes = ([(m["name"], m, f"members/{i}") for i, m in enumerate(doc["members"])] if doc["kind"] == "cluster"
             else [(None, doc, "")])
    problems = []
    for name, node, where in nodes:
        budget = node.get("memory_budget")
        if budget is None:
            continue
        mine = [(i, g) for i, g in enumerate(doc["guests"]) if exists(g) and (name is None or g.get("member") == name)]
        problems += [(f"guests/{i}/memory", "a guest of a node with a memory_budget states its memory")
                     for i, g in mine if "memory" not in g]
        guests = sum(g.get("memory", 0) for _, g in mine)
        shared = budget.get("gpu_shared_mib", 0)
        total = guests + node["arc_max_mib"] + budget["host_reserve_mib"] + shared
        if total > budget["mem_total_mib"]:
            problems.append((f"{where}/memory_budget".lstrip("/"),
                             f"guests {guests} + ARC {node['arc_max_mib']} + reserve {budget['host_reserve_mib']} + shared GPU "
                             f"{shared} = {total} MiB, over mem_total_mib {budget['mem_total_mib']}"))
    return problems


def covered(job, vmid):
    """Whether a backup job covers the VMID: its vmid list, or all minus exclude."""
    def ids(value):
        return {int(v) for v in str(value).split(",") if v.strip().isdigit()}
    if job.get("enabled") is False:
        return False
    if job.get("all"):
        return vmid not in ids(job.get("exclude", ""))
    return vmid in ids(job.get("vmid", ""))


def contained_problems(doc):
    """A contained guest's lan_peers name guests that are not contained and state a lan_address. Its address and a named
    peer's are inside lan.subnet and are not the host's or another of theirs; its backup choice is what backup_jobs does."""
    import ipaddress
    problems, seen = [], {}
    guests = {g["name"]: g for g in doc["guests"]}
    named = set()
    for i, g in enumerate(doc["guests"]):
        for name in g.get("lan_peers", []):
            named.add(name)
            peer = guests.get(name)
            why = ("is not a guest of the site" if peer is None else "is contained, a peer already" if peer.get("contained")
                   else "states no lan_address" if "lan_address" not in peer else None)
            if why:
                problems.append((f"guests/{i}/lan_peers", f"{name!r} {why}"))
    for i, g in enumerate(doc["guests"]):
        contained = g.get("contained")
        if not contained and (g["name"] not in named or "lan_address" not in g):
            continue
        lan = doc.get("lan")
        if lan is None:
            if contained:
                problems.append((f"guests/{i}/contained", "a contained guest needs the site's lan"))
            continue
        address, net = ipaddress.ip_address(g["lan_address"]), ipaddress.ip_network(lan["subnet"], strict=False)
        if address not in net or address in (net.network_address, net.broadcast_address):
            problems.append((f"guests/{i}/lan_address", f"{g['lan_address']} is not a host address of lan.subnet {lan['subnet']}"))
        taken = {lan["host_address"]: "the host's", lan["gateway"]: "the gateway's", lan["dhcp"]: "the DHCP server's",
                 lan["dns"]: "the resolver's", **seen}
        if g["lan_address"] in taken:
            problems.append((f"guests/{i}/lan_address", f"{g['lan_address']} is {taken[g['lan_address']]} address"))
        seen[g["lan_address"]] = f"{g['name']}'s"
        if not contained:
            continue
        jobs = [j["id"] for j in doc["backup_jobs"] if covered(j, g["vmid"])]
        if g["backup"] == "daily" and len(jobs) != 1:
            problems.append((f"guests/{i}/backup", f"daily, but {len(jobs)} backup_jobs entries cover VMID {g['vmid']}, not one"))
        if g["backup"] == "none" and jobs:
            problems.append((f"guests/{i}/backup", f"none, but backup_jobs {', '.join(jobs)} cover(s) VMID {g['vmid']}"))
    return problems


def reference_problems(doc, stem):
    """Key paths and problems the schema cannot express, for a schema-valid site file."""
    problems = []
    if doc["site"] != stem:
        problems.append(("site", f"{doc['site']!r} is not the file's name, {stem}"))
    guests, templates, images = doc["guests"], doc["templates"], {i["name"]: i for i in doc["images"]}
    problems += [(f"guests/{i}/name", f"{v!r} names an earlier guest too") for i, v in duplicates(guests, "name")]
    ids = [("templates", i, t["vmid"]) for i, t in enumerate(templates)] + [("guests", i, g["vmid"]) for i, g in enumerate(guests)]
    taken = {}
    for where, i, vmid in ids:
        if vmid in taken:
            problems.append((f"{where}/{i}/vmid", f"{vmid} is also {taken[vmid]}'s VMID"))
        taken.setdefault(vmid, f"{where}/{i}")
    if doc["kind"] == "cluster":
        members = {m["name"] for m in doc["members"]}
        problems += [(f"members/{i}/name", f"{v!r} names an earlier member too") for i, v in duplicates(doc["members"], "name")]
        if doc["state_host"] not in members:
            problems.append(("state_host", f"{doc['state_host']!r} is not one of members[].name"))
        problems += [(f"guests/{i}/member", f"{g['member']!r} is not one of members[].name")
                     for i, g in enumerate(guests) if g["member"] not in members]
    problems += host_path_problems(doc)
    problems += budget_problems(doc) + contained_problems(doc)
    # The host reads a VM's verdict through its guest agent.
    problems += [(f"guests/{i}/heartbeat_probe", "a probed VM needs options.agent: true") for i, g in enumerate(guests)
                 if g.get("heartbeat_probe") and g["kind"] == "vm" and (g.get("options") or {}).get("agent") is not True]
    for i, t in enumerate(templates):
        if "image" in t and images.get(t["image"], {}).get("content") != "iso":
            problems.append((f"templates/{i}/image", f"{t['image']!r} is not an images[].name of content iso"))
    names = {t["name"] for t in templates}
    for i, g in enumerate(guests):
        if "template" not in g:
            continue
        if g["kind"] == "vm" and g["template"] not in names:
            problems.append((f"guests/{i}/template", f"{g['template']!r} is not one of templates[].name"))
        if g["kind"] == "lxc" and images.get(g["template"], {}).get("content") != "vztmpl":
            problems.append((f"guests/{i}/template", f"{g['template']!r} is not an images[].name of content vztmpl"))
    return problems


def site_problems(config):
    import yaml
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    nodes = config / "nodes"
    entries = sorted(nodes.iterdir()) if nodes.is_dir() else []
    files = [f for f in entries if f.is_file() and f.suffix == ".yml" and not f.name.startswith(".")]
    problems = [f"nodes/{f.name}: nodes/ holds only <site>.yml files" for f in entries if f not in files]
    for f in files:
        name = f"nodes/{f.name}"
        try:
            doc = yaml.safe_load(f.read_text())
        except yaml.YAMLError as e:
            problems.append(f"{name}: not YAML ({e.__class__.__name__})")
            continue
        found = sorted(validator.iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path])
        for e in found:
            problems.append(f"{name}: {'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}")
        if not found:
            problems += [f"{name}: {path}: {why}" for path, why in reference_problems(doc, f.stem)]
    return problems, files


def main(argv):
    if len(argv) == 2 and argv[0] == "--sites":
        problems, files = site_problems(Path(argv[1]).resolve())
        print("\n".join(problems) or f"{len(files)} site file(s) valid: {', '.join(f'nodes/{f.name}' for f in files) or 'none'}")
        return 1 if problems else 0
    if len(argv) == 2 and argv[0] == "--newest":
        tag = newest(argv[1], sys.stdin.read().split())
        if tag is None:
            print(f"no vX.Y.Z on stdin is inside {argv[1]!r}, or that is not a list of <op>vX.Y.Z", file=sys.stderr)
            return 1
        print(tag)
        return 0
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    config, compat, platform = (Path(a).resolve() for a in argv)
    os.environ["PLATFORM_INSTANCE_DIR"] = str(config)  # check_instance loads the instance when imported
    sys.path.insert(0, str(platform / "scripts"))
    import check_instance

    problems, pin = platform_pin(check_instance, config / ".github" / "workflows")
    if pin:
        problems += head_problems(platform, *pin[:3])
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
