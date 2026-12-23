#!/usr/bin/env python3
"""The Terraform jobs' helper on the runner; prints names, never a setting's value.
  gate <plan.json> [--site F] [--target <guest>]  an importing plan imports only (N to import, 0 to add, 0 to change,
      0 to destroy); with a target, the plan only creates it or changes nothing; a destroy is admitted only of a guest the
      site file sets down, at its disposable address. Prints `import <guest>`, `destroy <guest>`; exits 1 with reasons.
  down --site F  `<guest> <vmid>` for each guest the site file sets down.
  missing-keys --site F --inventory D  adopted configured guests whose alias has no line in known_hosts(_guests).
  where --site F --resources R --addresses A [--held] <guest>...  `<guest> <kind> <vmid> <host> <address>` for each;
      --held leaves out, and names on stderr, a guest Proxmox does not hold.
  render --site F --inventory D --title T [...]  the job summary in Markdown; a file given but absent is left out."""
import argparse
import json
import re
import sys
from pathlib import Path

import yaml

GUESTS = {"proxmox_virtual_environment_container", "proxmox_virtual_environment_vm"}
DESTROYED = re.compile(r'proxmox_virtual_environment_(?:container|vm)\.disposable\["([a-z0-9][a-z0-9-]*)"\]: Destruction complete.*')


def load_json(path):
    return json.loads(Path(path).read_text())


def destroys(changes):
    """The guests a plan's resource changes only delete, at a disposable address."""
    return [rc.get("index") for rc in changes
            if rc["change"]["actions"] == ["delete"] and rc["type"] in GUESTS and rc.get("name") == "disposable"]


def gate(plan, target, down=()):
    problems, imports = [], []
    changes = plan.get("resource_changes") or []
    gone = [n for n in destroys(changes) if n in down]
    for rc in changes:
        actions, addr = rc["change"]["actions"], rc["address"]
        importing = "importing" in rc["change"]
        if "delete" in actions and not (actions == ["delete"] and rc["type"] in GUESTS and rc.get("name") == "disposable"
                                        and rc.get("index") in down):
            problems.append(f"{addr}: {'/'.join(actions)}; Terraform destroys only a guest whose entry says state: down")
        if target is not None:
            if importing:
                problems.append(f"{addr}: an import in a targeted plan")
            elif actions != ["no-op"] and not (rc.get("index") == target and rc["type"] in GUESTS and actions == ["create"]):
                problems.append(f"{addr}: {'/'.join(actions)}; this run may only create {target}")
        elif importing:
            imports.append(rc.get("index"))
    if target is not None and not any(rc.get("index") == target and rc["type"] in GUESTS for rc in changes):
        problems.append(f"the plan holds no {target}: it is neither created nor in the state")
    if imports:
        problems += [f"{rc['address']}: {'/'.join(rc['change']['actions'])} in an importing plan; it must only import "
                     "(fix the site file, never apply)" for rc in changes if rc["change"]["actions"] != ["no-op"]]
    return problems, imports, gone


def guests(site):
    return yaml.safe_load(Path(site).read_text()).get("guests") or []


def inventory_hosts(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "hosts" and isinstance(v, dict):
                yield from v
            else:
                yield from inventory_hosts(v)


def missing_keys(site, inventory):
    inv = Path(inventory)
    known = set()
    for name in ("known_hosts", "known_hosts_guests"):
        f = inv / name
        for line in f.read_text().splitlines() if f.is_file() else []:
            if line.strip() and not line.startswith("#"):
                known |= set(line.split()[0].split(","))
    hosts = set(inventory_hosts(yaml.safe_load((inv / "hosts.yml").read_text())))
    return [g for g in guests(site) if g.get("adopted") and g.get("configure", True) and not g.get("retired")
            and "unmanaged_reason" not in g and (g["name"] not in hosts or g["name"] not in known)]


def where(site, resources, addresses, names, held=False):
    doc = yaml.safe_load(Path(site).read_text())
    by_name = {g["name"]: g for g in doc.get("guests") or []}
    # Proxmox reports a guest's node by the node's own name; the addresses and SSH go by the host's (a standalone site's
    # `node` is the one place the two differ).
    hosts = ({doc.get("node", doc["host"]): doc["host"]} if doc["kind"] == "standalone"
             else {m["name"]: m["name"] for m in doc["members"]})
    nodes = {r["vmid"]: r.get("node") for r in load_json(resources) if "vmid" in r}
    addr = load_json(addresses)
    out = []
    for n in names:
        g = by_name.get(n)
        if g is None:
            sys.exit(f"{n} is not a guest of the site")
        if held and g["vmid"] not in nodes:
            print(f"{n} (vmid {g['vmid']}): Proxmox holds no such guest", file=sys.stderr)
            continue
        node = nodes.get(g["vmid"])
        host = hosts.get(node)
        if host not in addr:
            sys.exit(f"{n} (vmid {g['vmid']}) runs on no host of the site ({node})")
        out.append(f"{n} {g['kind']} {g['vmid']} {host} {addr[host]}")
    return out


def text(path):
    return Path(path).read_text() if path and Path(path).is_file() else None


def host_key(raw):
    raw = (raw or "").strip()
    if raw.startswith("{"):
        try:
            raw = (json.loads(raw).get("out-data") or "").strip()
        except ValueError:
            return None
    return raw if raw.startswith(("ssh-", "ecdsa-")) and "\n" not in raw else None


def pending_keys(raw):
    return sorted({line.split()[1].rstrip(":") for line in raw.splitlines() if line.startswith(("new ", "del ")) and len(line.split()) > 1})


def render(a):
    out = [f"## {a.title}", ""]
    plan_text = text(a.plan_text)
    if plan_text is not None:
        result = [x for x in plan_text.splitlines() if x.startswith(("Plan:", "No changes."))]
        out += ["### Plan", "", f"`{result[-1].strip()}`" if result else "No plan result line: see the job log.", "",
                "<details><summary>terraform show</summary>", "", "```", plan_text.rstrip(), "```", "</details>", ""]
    notice = text(a.restart_notice)
    if notice and notice.strip():
        out += [notice.rstrip(), ""]
    if a.plan_json and Path(a.plan_json).is_file():
        shown = load_json(a.plan_json)
        gone = destroys(shown.get("resource_changes") or [])
        if gone:
            out += ["### Destroys", "", "Set down in the site file (`state: down`); the apply destroys each with its disks. "
                    "Then remove its tailnet node with `node-admin` `remove-device`.", "", *[f"- `{n}`" for n in gone], ""]
        waiting = (shown.get("planned_values", {}).get("outputs", {}).get("waiting") or {}).get("value") or []
        if waiting:
            out += ["### Waiting for add-guest", "", "New in the site file; `proxmox-apply` never creates a guest: run `add-guest` for each.",
                    "", *[f"- `{n}`" for n in waiting], ""]
    admitted = (text(a.admitted) or "").strip()
    if re.fullmatch("[0-9a-f]{64}", admitted):
        out += ["### To apply this plan", "", "Read the plan above. To apply exactly it, run this workflow again with the same inputs "
                "and this `plan_sha256`:", "", f"`{admitted}`", "", "A later plan replaces it; the apply refuses any other plan, and "
                "this plan at any other commit of this repository.", ""]
    removed = text(a.retired)
    if removed is not None:
        names = [x.split()[1] for x in removed.splitlines() if x.startswith("removed ")]
        out += ["### Retired", "", *([f"- `{n}`: forgotten by Terraform, still running" for n in names] or ["Nothing to retire."]), ""]
    applied = text(a.apply_log)
    if applied is not None:
        result = [x for x in applied.splitlines() if x.startswith(("Apply complete!", "Error:"))]
        out += ["### Apply", "", f"`{result[-1].strip()}`" if result else "No apply result line: see the job log.", ""]
        gone = [m.group(1) for m in map(DESTROYED.fullmatch, applied.splitlines()) if m]
        if gone:
            out += ["### Destroyed", "", "Set down in the site file; remove each one's tailnet node with `node-admin` `remove-device`.",
                    "", *[f"- `{n}`" for n in gone], ""]
        if a.after_plan:
            after = text(a.after_plan)
            result = [x for x in (after or "").splitlines() if x.startswith(("Plan:", "No changes."))]
            out += ["### After the apply", "", "What a plan of the site made after it (and saved nowhere) would still do:", "",
                    f"`{result[-1].strip()}`" if result else "No plan was made, or it has no result line: see the job log.", ""]
            if after is not None:
                out += ["<details><summary>terraform show</summary>", "", "```", after.rstrip(), "```", "</details>", ""]
    pending = {}
    for line in (text(a.root_only) or "").splitlines():
        if line.startswith("pending-restart "):
            pending.setdefault(line.split()[1], []).append("root-only settings")
    if a.pending_dir and Path(a.pending_dir).is_dir():
        for f in sorted(Path(a.pending_dir).iterdir()):
            keys = pending_keys(f.read_text())
            if keys:
                pending.setdefault(f.name, []).append("Proxmox: " + ", ".join(keys))
    if pending:
        out += ["### Pending a restart", "", "Applied at the guest's next restart, which is the owner's:", "",
                *[f"- `{g}`: {'; '.join(why)}" for g, why in sorted(pending.items())], ""]
    if a.host_keys_dir:
        keys = Path(a.host_keys_dir)
        missing = missing_keys(a.site, a.inventory)
        if missing:
            out += ["### Host keys to pin", "", "Adopted guests with no line in `known_hosts` or `known_hosts_guests`; pin each with "
                    "`node-admin` `pin-host-key`:", ""]
            for g in missing:
                key = host_key(text(keys / g["name"]))
                out.append(f"- `{g['name']}`: `{key}`" if key else f"- `{g['name']}`: not read")
            out.append("")
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("plan")
    g.add_argument("--site")
    g.add_argument("--target")
    d = sub.add_parser("down")
    d.add_argument("--site", required=True)
    m = sub.add_parser("missing-keys")
    m.add_argument("--site", required=True)
    m.add_argument("--inventory", required=True)
    w = sub.add_parser("where")
    w.add_argument("--site", required=True)
    w.add_argument("--resources", required=True)
    w.add_argument("--addresses", required=True)
    w.add_argument("--held", action="store_true")
    w.add_argument("guests", nargs="*")
    r = sub.add_parser("render")
    for opt in ("site", "inventory", "title"):
        r.add_argument(f"--{opt}", required=True)
    for opt in ("plan-text", "plan-json", "restart-notice", "admitted", "retired", "apply-log", "after-plan", "root-only", "pending-dir", "host-keys-dir"):
        r.add_argument(f"--{opt}")
    a = p.parse_args()
    if a.cmd == "gate":
        try:
            down = {g["name"] for g in guests(a.site) if g.get("state") == "down"} if a.site else set()
            problems, imports, gone = gate(load_json(a.plan), a.target, down)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as e:
            sys.exit(f"the plan or the site file is unreadable ({type(e).__name__}); nothing passes")
        for x in problems:
            print(x, file=sys.stderr)
        if problems:
            sys.exit(1)
        print("".join([f"import {n}\n" for n in imports] + [f"destroy {n}\n" for n in gone]), end="")
    elif a.cmd == "down":
        print("".join(f"{g['name']} {g['vmid']}\n" for g in guests(a.site) if g.get("state") == "down"), end="")
    elif a.cmd == "missing-keys":
        print("".join(f"{g['name']} {g['kind']} {g['vmid']}\n" for g in missing_keys(a.site, a.inventory)), end="")
    elif a.cmd == "where":
        print("".join(x + "\n" for x in where(a.site, a.resources, a.addresses, a.guests, a.held)), end="")
    else:
        print(render(a))


if __name__ == "__main__":
    main()
