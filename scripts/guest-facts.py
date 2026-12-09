#!/usr/bin/env python3
"""guest-facts.py <instance> <site> <guest>: what add-guest needs about one guest, as key=value lines for $GITHUB_OUTPUT.

tag, recipients (the node's key and the owner's, as .sops.yaml's rule for the guest's join file lists them), alias (the
inventory hostname; empty for a configure: false guest), tailnet_name, environment, plays (JSON), configure. Prints
nothing and fails, with the reason, for a retired or unmanaged guest, or one whose inventory entry does not match its
configure."""
import json
import re
import sys
from pathlib import Path

import yaml

NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
TAG = re.compile(r"tag:[a-z0-9][a-z0-9-]*")
SSH_ED25519 = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}")
PLAYS = (("guests", "guest"), ("database", "db-host"), ("apps", "app-host"))


def refuse(why):
    sys.exit(f"guest-facts: {why}; nothing is output")


def load(path):
    try:
        return yaml.safe_load(Path(path).read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        refuse(f"{path} is unreadable ({type(e).__name__})")


def inventory(inst):
    """(groups: {group: set of hosts}, host_vars: {host: {...}}, group_vars: {group: {...}}) of hosts.yml."""
    groups, host_vars, group_vars = {}, {}, {}

    def walk(name, node):
        node = node or {}
        members = groups.setdefault(name, set())
        group_vars.setdefault(name, {}).update(node.get("vars") or {})
        for h, v in (node.get("hosts") or {}).items():
            members.add(h)
            host_vars.setdefault(h, {}).update(v or {})
        for child, sub in (node.get("children") or {}).items():
            walk(child, sub)
            members |= groups[child]

    walk("all", load(inst / "inventory/hosts.yml").get("all"))
    for d in (inst / "inventory/group_vars").glob("*"):
        for f in sorted(d.glob("*.yml")) if d.is_dir() else []:
            group_vars.setdefault(d.name, {}).update(load(f))
    return groups, host_vars, group_vars


def plain(value, what):
    if not isinstance(value, str) or "{{" in value or "{%" in value:
        refuse(f"{what} is not a plain value in the inventory")
    return value


def two(key):
    return " ".join(str(key).split()[:2])


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: guest-facts.py <instance> <site> <guest>")
    inst, site_name, name = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    for value, what in ((site_name, "the site"), (name, "the guest")):
        if not NAME.fullmatch(value):
            refuse(f"{what} is not a plain name")
    site = load(inst / f"nodes/{site_name}.yml")
    guest = next((g for g in site.get("guests") or [] if isinstance(g, dict) and g.get("name") == name), None)
    if guest is None:
        refuse(f"{name} is not a guest of nodes/{site_name}.yml")
    if guest.get("retired"):
        refuse(f"{name} is retired")
    if "unmanaged_reason" in guest:
        refuse(f"{name} is unmanaged ({guest['unmanaged_reason']!s:.80})")
    configure = guest.get("configure", True) is not False
    groups, host_vars, group_vars = inventory(inst)
    in_inventory = name in groups.get("all", set())
    if configure and not in_inventory:
        refuse(f"{name} has configure: true but is not in the inventory")
    if not configure and in_inventory:
        refuse(f"{name} has configure: false but is in the inventory")

    all_vars = group_vars.get("all", {})
    member_of = {g for g, hosts in groups.items() if name in hosts and g != "all"}
    if configure:
        found = {host_vars[name]["tailnet_host_tag"]} if "tailnet_host_tag" in host_vars.get(name, {}) else \
            {group_vars[g]["tailnet_host_tag"] for g in member_of if "tailnet_host_tag" in group_vars.get(g, {})}
        if len(found) != 1:
            refuse(f"{name} has {'no' if not found else 'more than one'} tailnet_host_tag in the inventory")
        tag = plain(found.pop(), "tailnet_host_tag")
        tailnet_name = plain(all_vars.get("db_tailnet_hostname"), "db_tailnet_hostname") if "database" in member_of else name
    else:
        tag, tailnet_name = f"tag:{name}", name
    if not TAG.fullmatch(tag) or not NAME.fullmatch(tailnet_name):
        refuse(f"{name}'s tag or tailnet name is not plain")

    rules = (load(inst / ".sops.yaml").get("creation_rules")) or []
    join = f"secrets/nodes/{site_name}/join/{name}.sops.yaml"
    rule = next((r for r in rules if isinstance(r, dict) and re.search(str(r.get("path_regex") or ""), join)), None)
    owner = two(plain(all_vars.get("sops_owner_recipient"), "sops_owner_recipient") or "")
    keys = [two(k) for k in str((rule or {}).get("age") or "").split(",") if k.strip()]
    if owner not in keys or len(set(keys)) != 2:
        refuse(f".sops.yaml's rule for {join} must list exactly the owner's and the node's keys")
    node = next(k for k in keys if k != owner)
    if not (SSH_ED25519.fullmatch(node) and SSH_ED25519.fullmatch(owner)):
        refuse("the node's and the owner's recipients must be ssh-ed25519 keys")

    secrets = guest.get("secrets", "shared")
    for key, value in (("tag", tag), ("recipients", f"{node},{owner}"), ("alias", name if configure else ""),
                       ("tailnet_name", tailnet_name), ("environment", f"proxmox-{site_name}" if secrets == "node" else "production"),
                       ("plays", json.dumps([p for g, p in PLAYS if g in member_of])), ("configure", str(configure).lower())):
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
