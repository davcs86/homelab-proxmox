#!/usr/bin/env python3
"""guest-facts.py [--first-contact] <instance> <site> <guest>: what add-guest needs about one guest, as key=value lines
for $GITHUB_OUTPUT: tag, recipients (the node's key and the owner's, as .sops.yaml's rule for the guest's join file lists
them), alias (the inventory hostname), tailnet_name, environment, plays (JSON), runs (JSON: what home-play.yml is called with for
each play but guest), code_repository, code_ref and code_playbook (the inventory's guest_code, or empty), configure. Prints nothing and fails, with
the reason, for a retired or unmanaged guest, one whose inventory entry does not match its configure, a configured one
with no tailnet_host_tag, or (--first-contact) an adopted or configure: false guest. A configure: false guest is Terraform
only: empty tag, recipients and alias, plays and runs [], its site-file name as tailnet_name.

guest-facts.py --peer <instance> <environment> <site> <host>: name=<the tailnet name the host joined as>, for the runner to
look it up (an empty host: the database group's); fails when the environment does not match the host's secrets."""
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
TAG = re.compile(r"tag:[a-z0-9][a-z0-9-]*")
SSH_ED25519 = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}")
# Inventory group, the play's name in `plays`, and what home-play.yml is called with for it (None: another workflow runs it).
PLAYS = (("guests", "guest", {"playbook": "guest"}),
         ("database", "db-host", {"playbook": "db", "address_variable": "db_tailnet_address", "host_group": "database",
                                  "timeout_minutes": 45}),
         ("apps", "app-host", {"playbook": "app", "address_variable": "app_tailnet_address"}),
         ("llms", "llm-host", {"playbook": "llm"}),
         ("backups", "backup-host", None),
         ("prints", "print-host", {"playbook": "print"}),
         ("memories", "memory-host", {"playbook": "memory"}),
         ("service_vms", "service-vm", {"playbook": "service-vm"}))
RUN = {"address_variable": "ansible_host", "host_group": "", "timeout_minutes": 30}  # home-play.yml's defaults, every key for a matrix
REPOSITORY, COMMIT, PLAY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"), re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}"), re.compile(r"[a-z][a-z0-9-]*")
CODE = ("repository", "ref", "playbook")  # the inventory's guest_code: the play of a guest whose service has its own repository


def refuse(why):
    sys.exit(f"guest-facts: {why}; nothing is output")


def load(path):
    try:
        return yaml.safe_load(Path(path).read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        refuse(f"{path} is unreadable ({type(e).__name__})")


def inventory(inst):
    """(groups: {group: every host in it or its children}, hostvars: {host: its inventory variables}), as Ansible merges
    them (ansible-inventory: hosts.yml, group_vars and host_vars, in Ansible's own precedence)."""
    r = subprocess.run(["ansible-inventory", "-i", str(inst / "inventory/hosts.yml"), "--list"], capture_output=True, text=True,
                       check=False)
    try:
        doc = json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        refuse("the inventory does not load (ansible-inventory failed)")
    groups = {}

    def members(g):
        if g not in groups:
            node = doc.get(g) or {}
            groups[g] = set(node.get("hosts") or [])
            for child in node.get("children") or []:
                groups[g] |= members(child)
        return groups[g]

    for g in [k for k in doc if k != "_meta"]:
        members(g)
    hostvars = (doc.get("_meta") or {}).get("hostvars") or {}
    return groups, {h: hostvars.get(h) or {} for h in groups.get("all", set())}


def tailnet_name(groups, hostvars, host):
    """The hostname a host joins the tailnet as: db_tailnet_hostname in group database, else its inventory name."""
    if host in groups.get("database", set()):
        name = plain(hostvars[host].get("db_tailnet_hostname"), "db_tailnet_hostname")
    else:
        name = host
    if not NAME.fullmatch(name):
        refuse(f"{host}'s tailnet name is not plain")
    return name


def site_guests(inst):
    """{(site, guest name): guest} of every nodes/<site>.yml."""
    return {(f.stem, g["name"]): g for f in sorted((inst / "nodes").glob("*.yml"))
            for g in load(f).get("guests") or [] if isinstance(g, dict) and isinstance(g.get("name"), str)}


def peer(inst, environment, site_name, host):
    groups, hostvars = inventory(inst)
    hosts = [host] if host else sorted(groups.get("database", set()))
    if not hosts:
        refuse("no host given and the inventory's database group is empty")
    for h in hosts:
        if h not in groups.get("all", set()):
            refuse(f"{h} is not in the inventory")
        node = [s for (s, g), v in site_guests(inst).items() if g == h and v.get("secrets") == "node" and not v.get("retired")]
        if environment == f"proxmox-{site_name}" and NAME.fullmatch(site_name):
            if site_name not in node:
                refuse(f"{environment} runs only a secrets: node guest of nodes/{site_name}.yml, and {h} is not one")
        elif environment == "production":
            if node:
                refuse(f"{h} is a secrets: node guest of nodes/{node[0]}.yml: run it with environment proxmox-{node[0]}")
        else:
            refuse("the environment is neither production nor proxmox-<site> of a plain site")
    names = {tailnet_name(groups, hostvars, h) for h in hosts}
    if len(names) != 1:
        refuse("the database group's hosts join the tailnet under more than one name")
    print(f"name={names.pop()}")


def plain(value, what):
    if not isinstance(value, str) or "{{" in value or "{%" in value:
        refuse(f"{what} is not a plain value in the inventory")
    return value


def two(key):
    return " ".join(str(key).split()[:2])


def main():
    args = sys.argv[1:]
    if len(args) == 5 and args[0] == "--peer":
        return peer(Path(args[1]), *args[2:])
    first_contact = bool(args) and args[0] == "--first-contact"
    args = args[1:] if first_contact else args
    if len(args) != 3:
        sys.exit("usage: guest-facts.py [--first-contact] <instance> <site> <guest> | --peer <instance> <environment> <site> <host>")
    inst, site_name, name = Path(args[0]), args[1], args[2]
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
    if guest.get("state") == "down":
        refuse(f"{name} is set down (state: down): set it up first")
    configure = guest.get("configure", True) is not False
    if first_contact and not configure:
        refuse(f"{name} is configure: false: Terraform only, no first contact")
    if first_contact and guest.get("adopted"):
        refuse(f"{name} is adopted: first contact would restart a serving guest")
    groups, hostvars = inventory(inst)
    in_inventory = name in groups.get("all", set())
    if configure and not in_inventory:
        refuse(f"{name} has configure: true but is not in the inventory")
    if not configure and in_inventory:
        refuse(f"{name} has configure: false but is in the inventory")

    secrets = guest.get("secrets", "shared")
    environment = f"proxmox-{site_name}" if secrets == "node" else "production"
    if not configure:  # Terraform only: no play, tag, join key or first contact
        for key, value in (("tag", ""), ("recipients", ""), ("alias", ""), ("tailnet_name", name),
                           ("environment", environment), ("plays", "[]"), ("runs", "[]"), *((f"code_{k}", "") for k in CODE),
                           ("configure", "false")):
            print(f"{key}={value}")
        return

    host = hostvars.get(name, {})
    member_of = {g for g, hosts in groups.items() if name in hosts and g != "all"}
    if "tailnet_host_tag" not in host:
        refuse(f"{name} has no tailnet_host_tag in the inventory")
    tag = plain(host["tailnet_host_tag"], "tailnet_host_tag")
    if not TAG.fullmatch(tag):
        refuse(f"{name}'s tailnet_host_tag is not plain")

    code = host.get("guest_code", {})
    if not isinstance(code, dict) or (code and (set(code) != set(CODE) or not all(isinstance(v, str) for v in code.values()))):
        refuse(f"{name}'s guest_code is not repository, ref and playbook, each a string")
    if code and not (REPOSITORY.fullmatch(code["repository"]) and COMMIT.fullmatch(code["ref"]) and PLAY.fullmatch(code["playbook"])):
        refuse(f"{name}'s guest_code needs an owner/name repository, a full commit SHA as ref and a plain playbook name")

    rules = (load(inst / ".sops.yaml").get("creation_rules")) or []
    join = f"secrets/nodes/{site_name}/join/{name}.sops.yaml"
    rule = next((r for r in rules if isinstance(r, dict) and re.search(str(r.get("path_regex") or ""), join)), None)
    owner = two(plain(host.get("sops_owner_recipient"), "sops_owner_recipient") or "")
    keys = [two(k) for k in str((rule or {}).get("age") or "").split(",") if k.strip()]
    if owner not in keys or len(set(keys)) != 2:
        refuse(f".sops.yaml's rule for {join} must list exactly the owner's and the node's keys")
    node = next(k for k in keys if k != owner)
    if not (SSH_ED25519.fullmatch(node) and SSH_ED25519.fullmatch(owner)):
        refuse("the node's and the owner's recipients must be ssh-ed25519 keys")

    for key, value in (("tag", tag), ("recipients", f"{node},{owner}"), ("alias", name),
                       ("tailnet_name", tailnet_name(groups, hostvars, name)), ("environment", environment),
                       ("plays", json.dumps([p for g, p, _ in PLAYS if g in member_of])),
                       ("runs", json.dumps([RUN | run for g, p, run in PLAYS if g in member_of and run and p != "guest"])),
                       *((f"code_{k}", code.get(k, "")) for k in CODE), ("configure", "true")):
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
