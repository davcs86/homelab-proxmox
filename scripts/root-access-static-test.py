#!/usr/bin/env python3
"""Root access on a Proxmox host is never changed by this repository's automation (spec 5.6, statically); it fails closed.
Terraform: only *.tf, the lock file, tests/*.tftest.hcl and their tests/fixtures/*.yml; parsed with python-hcl2; only
the allowed top-level blocks, the guest resources (each with prevent_destroy but `disposable`, which is over
local.disposable and otherwise its file's `guest`; only the nested blocks they use, no
provisioner, connection, hookscript or bind mount, no firewall but the NIC firewall flags in ignore_changes), a provider
with only its endpoint, no module or data block, the lock at pins.yml's provider version, nothing under .terraform in
git. Roles, playbooks, templates, workflows and the actions they use: no protected path (normalised; ~ is root's home under Ansible), no root
account, user or key, no firewall module or command, ssh never stopped or removed, no Proxmox Ansible module, pvecm or
HTTP client to the API, the API's address only in a uri url (and the provider's endpoint in terraform/main.tf), no qm or
pct set or create with a hookscript, args or a host-path mount point, no PROXMOX_VE_* variable but the API token, no
Terraform CLI override, none of the token's forbidden privileges, and pvesh, pveum and the API (uri) only in ALLOWED's
shapes. Run with no argument: the repository passes, every forbidden fixture fails with its own finding and every allowed
shape passes; with a directory: checks that tree."""
import functools
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import hcl2
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCOPE = ("terraform", "roles", "playbooks", "templates", ".github/workflows", ".github/actions")

# ---- Terraform
LXC, VM = "proxmox_virtual_environment_container", "proxmox_virtual_environment_vm"
IPCONFIG = {"ip_config": {"ipv4": {}}, "dns": {}}
GUEST_BLOCKS = {
    LXC: {"operating_system": {}, "cpu": {}, "memory": {}, "disk": {}, "mount_point": {}, "network_interface": {}, "features": {},
          "initialization": IPCONFIG},
    VM: {"clone": {}, "cpu": {}, "agent": {}, "operating_system": {}, "serial_device": {}, "vga": {}, "memory": {}, "disk": {},
         "network_device": {}, "initialization": IPCONFIG},
}
NIC = {LXC: "network_interface", VM: "network_device"}
NIC_INDEXES = 32  # bpg/proxmox's MaxItems for both NIC blocks at the pinned version
TOP_BLOCKS = {"terraform", "provider", "locals", "variable", "output", "resource", "import"}
TEST_BLOCKS = {"mock_provider", "variables", "run"}
PROVIDER_ATTRS = {"endpoint"}
PROVIDER = "registry.terraform.io/bpg/proxmox"
HOOKSCRIPT = {"hook_script_file_id", "hook_script"}
TF_FILE = re.compile(r"[^/]+\.tf|\.terraform\.lock\.hcl|tests/[^/]+\.tftest\.hcl|tests/fixtures/[^/]+\.yml")
META = {"__is_block__", "__comments__", "__inline_comments__"}
API_ADDRESS = re.compile(r":8006\b|/api2/")
SECRET_NAME = re.compile(r"token|secret|password|passwd|passphrase|credential|ticket|otp|private|key", re.I)


class Block:
    def __init__(self, kind, labels, attrs, blocks):
        self.kind, self.labels, self.attrs, self.blocks = kind, labels, attrs, blocks


def named(kind, labels):
    return " ".join([kind, *labels])


def unquote(s):
    return s[1:-1] if isinstance(s, str) and len(s) > 1 and s[0] == s[-1] == '"' else s


def hcl_unescape(s):
    esc = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
    return re.sub(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|[nrt\"\\])",
                  lambda m: chr(int(m[1][1:], 16)) if m[1][0] in "uU" else esc[m[1]], s) if isinstance(s, str) else s


def _blockish(x):
    if not isinstance(x, dict):
        return False
    keys = [k for k in x if k not in META]
    return bool(x.get("__is_block__")) or (len(keys) == 1 and _blockish(x[keys[0]]))


def _block(kind, x, labels=()):
    if not x.get("__is_block__"):
        (label,) = [k for k in x if k not in META]
        return _block(kind, x[label], labels + (unquote(label),))
    attrs, blocks = {}, []
    for k, v in x.items():
        if k in META:
            continue
        if isinstance(v, list) and v and all(_blockish(i) for i in v):
            blocks += [_block(k, i) for i in v]
        else:
            attrs[k] = v
    return Block(kind, labels, attrs, blocks)


@functools.lru_cache(maxsize=None)
def parse_hcl(text):
    """The file as a root Block, or the parser's error class name."""
    try:
        return _block("", {**hcl2.loads(text), "__is_block__": True})
    except Exception as e:  # noqa: BLE001 - any parser failure is a finding
        return type(e).__name__


def tf_strings(v):
    if isinstance(v, dict):
        for k, x in v.items():
            if k not in META:
                yield k
                yield from tf_strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from tf_strings(x)
    elif isinstance(v, str):
        yield v


def descendants(b):
    for c in b.blocks:
        yield c
        yield from descendants(c)


def check_firewall(rel, b, out, guest=None):
    """No firewall attribute, block or reference, but a guest's NIC firewall flags in its ignore_changes."""
    if b.kind == "firewall" or "firewall" in b.labels:
        out.append(f"{rel}: a firewall block; Terraform never sets a firewall")
    for k, v in b.attrs.items():
        texts = [k, *tf_strings(v)]
        if guest and b.kind == "lifecycle" and k == "ignore_changes":
            ok = {f"${{{NIC[guest]}[{i}].firewall}}" for i in range(NIC_INDEXES)}
            texts = [t for t in texts if t not in ok]
        if any(re.search(r"\bfirewall\b", t) for t in texts):
            out.append(f"{rel}: firewall in {k}; Terraform never sets a firewall (only {NIC.get(guest, 'the NIC')}[i].firewall "
                       "may be ignored)")
    for c in b.blocks:
        check_firewall(rel, c, out, guest)


def check_guest_blocks(rel, name, blocks, allowed, out):
    for c in blocks:
        label = c.labels[0] if c.labels else ""
        if c.kind in ("provisioner", "connection"):
            out.append(f"{rel}: {name} has a {c.kind} block; Terraform runs nothing on a host")
        elif c.kind == "dynamic" and label in allowed:
            for content in c.blocks:
                if content.kind == "content":
                    check_guest_blocks(rel, name, content.blocks, allowed[label], out)
                else:
                    out.append(f"{rel}: {name}: dynamic {label} holds a {content.kind} block")
        elif c.kind in allowed:
            check_guest_blocks(rel, name, c.blocks, allowed[c.kind], out)
        else:
            out.append(f"{rel}: {name} has a {named(c.kind, c.labels)} block; the guest resources use only {', '.join(sorted(allowed))}")


def shape(b, top=True):
    """A guest resource block without its name, its for_each and a true prevent_destroy: what guest and disposable share."""
    attrs = {k: v for k, v in b.attrs.items()
             if not (top and k == "for_each") and not (b.kind == "lifecycle" and k == "prevent_destroy" and v is True)}
    return (b.kind, b.labels[:1] if top else b.labels, repr(sorted(attrs.items())), [shape(c, False) for c in b.blocks])


def check_guest(rel, b, out, peers=()):
    rtype, name = b.labels[0], ".".join(b.labels)
    life = [c for c in b.blocks if c.kind == "lifecycle"]
    protected = any(c.attrs.get("prevent_destroy") is True for c in life)
    if b.labels[1] == "disposable":
        # The one guest resource Terraform may destroy: the guests with state, and otherwise the protected block.
        if not re.match(r"\$\{\s*\{\s*for\s+\w+\s*,\s*\w+\s+in\s+local\.disposable\s*:", str(b.attrs.get("for_each"))):
            out.append(f"{rel}: resource {name}: its for_each is not over local.disposable")
        twins = [p for p in peers if p.kind == "resource" and tuple(p.labels) == (rtype, "guest")]
        if protected or len(twins) != 1 or shape(twins[0]) != shape(b):
            out.append(f"{rel}: resource {name} is not {rtype}.guest of its file but for its for_each and prevent_destroy")
    elif not protected:
        out.append(f"{rel}: resource {name} lacks lifecycle prevent_destroy = true")
    for c in life:
        out += [f"{rel}: {name}: lifecycle holds a {d.kind} block" for d in c.blocks if d.kind not in ("precondition", "postcondition")]
    check_guest_blocks(rel, name, [c for c in b.blocks if c.kind != "lifecycle"], GUEST_BLOCKS[rtype], out)
    for c in [b, *descendants(b)]:
        out += [f"{rel}: {name} sets {k}; a hookscript runs as root on the host" for k in c.attrs if k in HOOKSCRIPT]
        vol = hcl_unescape(unquote(c.attrs.get("volume"))) if c.kind in ("mount_point", "content") else None
        if isinstance(vol, str) and vol.startswith("/"):
            out.append(f"{rel}: {name} mounts the host path {vol}; a mount point is a storage volume")


def check_tf_file(rel, text, out):
    root = parse_hcl(text)
    if isinstance(root, str):
        out.append(f"{rel}: not parsed by python-hcl2 ({root}); the check fails closed")
        return
    out += [f"{rel}: a top-level attribute {k}" for k in root.attrs]
    guests = [id(d) for d in guest_dynamics(root)]
    for b in descendants(root):
        if b.kind in ("module", "provisioner", "connection", "data") or (b.kind == "dynamic" and id(b) not in guests):
            out.append(f"{rel}: a {named(b.kind, ['.'.join(b.labels)])} block; the module is guests only, in one directory")
    for b in root.blocks:
        name = ".".join(b.labels)
        if b.kind not in TOP_BLOCKS:
            out.append(f"{rel}: a top-level {b.kind} {name} block; the module holds only {', '.join(sorted(TOP_BLOCKS))}")
        elif b.kind == "resource" and (len(b.labels) != 2 or b.labels[0] not in GUEST_BLOCKS):
            out.append(f"{rel}: resource {(b.labels or ('',))[0]} is not a guest resource; Terraform owns guests only")
        elif b.kind == "resource":
            check_guest(rel, b, out, root.blocks)
            check_firewall(rel, b, out, b.labels[0])
            continue
        elif b.kind == "provider":
            if b.labels != ("proxmox",):
                out.append(f"{rel}: provider {name}; only proxmox")
            out += [f"{rel}: provider {name} sets {k}; it has only its endpoint, auth comes from PROXMOX_VE_API_TOKEN"
                    for k in b.attrs if k not in PROVIDER_ATTRS]
            out += [f"{rel}: provider {name} has a {named(c.kind, c.labels)} block; an ssh block needs root's key"
                    for c in b.blocks]
        elif b.kind == "terraform":
            out += [f"{rel}: terraform sets {k}" for k in b.attrs if k != "required_version"]
            for c in b.blocks:
                if c.kind == "required_providers":
                    if set(c.attrs) != {"proxmox"} or unquote((c.attrs["proxmox"] or {}).get("source")) != "bpg/proxmox":
                        out.append(f"{rel}: required_providers other than proxmox = bpg/proxmox: {sorted(c.attrs)}")
                elif not (c.kind == "backend" and c.labels == ("local",) and not c.attrs and not c.blocks):
                    out.append(f"{rel}: terraform holds {named(c.kind, c.labels)}; only required_providers and an empty "
                               "backend \"local\"")
        elif b.kind == "variable" and SECRET_NAME.search(name) and b.attrs.get("sensitive") is not True:
            out.append(f"{rel}: variable {name} can carry a secret and is not sensitive = true")
        check_firewall(rel, b, out)


def guest_dynamics(root):
    return [d for b in root.blocks if b.kind == "resource" and b.labels and b.labels[0] in GUEST_BLOCKS for d in descendants(b)]


def check_tftest(rel, text, out):
    root = parse_hcl(text)
    if isinstance(root, str):
        out.append(f"{rel}: not parsed by python-hcl2 ({root}); the check fails closed")
        return
    out += [f"{rel}: a top-level {b.kind} block in a test" for b in root.blocks if b.kind not in TEST_BLOCKS]
    out += [f"{rel}: a {b.kind} block in a test; tests run the module with a mock provider only" for b in descendants(root)
            if b.kind in ("module", "provider")]


def tracked(root, sub):
    """The files git tracks under root/sub when root is a work tree's top level, else None."""
    top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode or Path(top.stdout.strip()).resolve() != root.resolve():
        return None
    return subprocess.run(["git", "-C", str(root), "ls-files", "--", sub], capture_output=True, text=True, check=True).stdout.split()


def check_lock(root, text, out):
    rel, want = "terraform/.terraform.lock.hcl", PROVIDER
    try:
        pins = yaml.safe_load((root / "playbooks/group_vars/all/pins.yml").read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        out.append(f"{rel}: playbooks/group_vars/all/pins.yml is missing or unreadable ({type(e).__name__}); the check fails closed")
        return
    pin, lock = pins.get("terraform_bpg_proxmox_version"), parse_hcl(text)
    if isinstance(lock, str):
        out.append(f"{rel}: not parsed by python-hcl2 ({lock}); the check fails closed")
        return
    out += [f"{rel}: a {named(b.kind, b.labels)} block; the lock holds {want} only" for b in lock.blocks
            if b.kind != "provider" or b.labels != (want,)]
    if [unquote(b.attrs.get("version")) for b in lock.blocks] != [pin] or not isinstance(pin, str):
        out.append(f"{rel}: {want}'s version is not pins.yml's terraform_bpg_proxmox_version ({pin})")


def provider_endpoint(text):
    """True when the text's proxmox provider block sets endpoint to the API's address."""
    top = parse_hcl(text)
    return not isinstance(top, str) and any(
        b.kind == "provider" and b.labels == ("proxmox",) and API_ADDRESS.search(str(unquote(b.attrs.get("endpoint"))))
        for b in top.blocks)


def check_module(root):
    out = []
    tf = root / "terraform"
    git = tracked(root, "terraform/.terraform")
    for f in sorted(p for p in tf.rglob("*") if p.is_file()):
        rel = f.relative_to(tf).as_posix()
        if rel.split("/")[0] == ".terraform":
            if git is None or f"terraform/{rel}" in git:
                out.append(f"terraform/{rel}: a file under terraform/.terraform; only terraform init writes there, never git")
            continue
        where, text = f"terraform/{rel}", f.read_text(errors="replace")
        if not TF_FILE.fullmatch(rel):
            out.append(f"{where}: not a module file (*.tf in terraform/), the lock file, tests/*.tftest.hcl or tests/fixtures/*.yml")
        elif rel.endswith(".tf"):
            check_tf_file(where, text, out)
        elif rel.endswith(".tftest.hcl"):
            check_tftest(where, text, out)
        elif rel == ".terraform.lock.hcl":
            check_lock(root, text, out)
        allowed = 1 if rel == "main.tf" and provider_endpoint(text) else 0
        if len(API_ADDRESS.findall(text)) > allowed:
            out.append(f"{where}: the Proxmox API's address outside the proxmox provider's endpoint in terraform/main.tf")
        if "root_ticket" in text:
            out.append(f"{where}: root_ticket; the provider authenticates with the API token only")
        out += check_text(where, [text], Context(root, where))
    return out


# ---- Roles, playbooks, templates, workflows
ROOT_SETTING = "a guest setting only root may make (hookscript, args or a host-path mount point)"
PATH_RULES = [(re.compile(rx), label) for rx, label in [
    (r"/root(/|$)", "/root"), (r"/etc/g?shadow", "/etc/shadow"), (r"/etc/ssh(/|$)", "/etc/ssh"),
    (r"/etc/pam\.d(/|$)", "/etc/pam.d"), (r"/etc/hosts\.allow", "/etc/hosts.allow"), (r"/etc/hosts\.deny", "/etc/hosts.deny"),
    (r"/etc/passwd", "/etc/passwd"), (r"/etc/group", "/etc/group"), (r"/etc/sudoers", "/etc/sudoers"),
    (r"/etc/pve/sdn/firewall(/|$)", "/etc/pve/sdn/firewall"), (r"/etc/pve/jobs\.cfg$", "/etc/pve/jobs.cfg"),
    (r"/etc/pve/(nodes/[^/]+/)?qemu-server(/|$)", "/etc/pve/qemu-server"), (r"/etc/pve/(nodes/[^/]+/)?lxc(/|$)", "/etc/pve/lxc"),
    (r"/etc/pve/firewall(/|$)", "/etc/pve/firewall"), (r"/etc/pve/priv(/|$)", "/etc/pve/priv"),
    (r"/etc/pve/nodes/[^/]+/host\.fw$", "/etc/pve/nodes/*/host.fw"), (r"/etc/pve/local(/|$)", "/etc/pve/local"),
    (r"/etc/pve/(user|domains)\.cfg$", "/etc/pve/user.cfg or domains.cfg"), (r"/etc/network/interfaces", "/etc/network/interfaces"),
    (r"/etc/nftables(\.conf|\.d)(/|$)", "nftables"), (r"/etc/iptables(/|$)", "/etc/iptables")]]
WORD_RULES = [(re.compile(rx), label) for rx, label in [
    (r"sshd_config", "sshd_config"), (r"root@pam", "root@pam"), (r"~root\b", "~root"),
    (r"\bPROXMOX_VE_(?!API_TOKEN\b)[A-Z0-9_]+", "a PROXMOX_VE_* variable other than PROXMOX_VE_API_TOKEN"),
    (r"\b(Sys\.Modify|Permissions\.Modify|User\.Modify|Realm\.[A-Za-z]+)\b", "a privilege terraform@pve never holds"),
    (r"\bsystemctl\b[^;&|\n]*\b(stop|disable|mask)\b[^;&|\n]*(?<![\w.-])sshd?(\.service|\.socket)?(?![\w.-])", "ssh stopped"),
    (r"\bservice\s+sshd?\s+stop\b", "ssh stopped"),
    (r"\b(apt-get|apt|aptitude|dpkg)\b[^;&|\n]*(?<!\S)(remove|purge|autoremove|-r|-P|--remove|--purge)(?!\S)[^;&|\n]*\bopenssh-server\b",
     "openssh-server removed"),
    (r"(?<![\w/.-])(curl|wget|https?)\s[^\n]*(:8006\b|/api2/)", "an HTTP client to the Proxmox API"),
    (r"(?<![\w/.-])pvecm\b", "pvecm"),
    (r"\b(qm|pct)\s+(set|create)\b[^;&|\n]*\s(-{1,2}(hookscript|args)\b|-{1,2}mp\d+[= ]['\"]?(volume=)?/)", ROOT_SETTING),
    (r"\bTF_CLI_(CONFIG_FILE|ARGS)\w*|\.terraformrc\b|\bterraform\.rc\b", "a Terraform CLI override")]]
PATH_TOKEN = re.compile(r"(?<![\w.$@~/-])(~[A-Za-z0-9_-]*)?/[^\s'\"`;,|&<>()\[\]{}*?=]*")
JINJA = re.compile(r"\{\{.*?\}\}", re.S)
LITERAL = re.compile(r"'([^']*)'|\"([^\"]*)\"")
ACCOUNT_CMD = re.compile(r"(?<![\w/.-])(chpasswd|passwd|usermod|chage|chsh|chfn)\b")
HTTP_CLIENTS = {"curl", "wget", "http", "https"}
PACKAGE_MODULES = {"apt", "package", "dnf", "yum"}
FIREWALL_MODULES = {"iptables", "ip6tables", "iptables_state", "ufw", "firewalld", "nftables"}
FIREWALL_CMDS = {"iptables", "ip6tables", "iptables-restore", "ip6tables-restore", "nft", "ufw", "firewall-cmd", "pve-firewall"}
SERVICE_MODULES = {"systemd", "systemd_service", "service", "sysvinit"}
SSH_UNITS = {"ssh", "sshd", "ssh.service", "sshd.service", "ssh.socket"}
PVESH_READ, PVESH_WRITE = {"get", "ls", "usage", "help"}, {"create", "set", "delete"}
PVEUM_ALIAS = {"useradd": ("user", "add"), "usermod": ("user", "modify"), "userdel": ("user", "delete"), "roleadd": ("role", "add"),
               "rolemod": ("role", "modify"), "roledel": ("role", "delete"), "aclmod": ("acl", "modify"), "acldel": ("acl", "delete")}
PVEUM_WORDS = {"user", "role", "acl", "group", "pool", "realm", "tfa", "passwd", "ticket", *PVEUM_ALIAS}
TF_USER, TF_ROLE, TF_TOKEN = "terraform@pve", "TerraformGuests", "homelab"
SEG = r"(?:[A-Za-z0-9][A-Za-z0-9._-]*|\{\{(?:(?!\.\.)[^{}/])*\}\})"
ACL_PATH = re.compile(rf"/vms|/storage/{SEG}|/sdn/zones/{SEG}")
ACL_OPTS = {"--path", "--roles", "--users", "--tokens", "--propagate", "--delete"}
PREFIX = re.compile(r"\w+=.*|sudo|-[nEH]|exec")
TRUE, FALSE = {True, "yes", "true", "True", "1", 1}, {False, "no", "false", "False", "0", 0}


class Context:
    def __init__(self, root, rel):
        self.root, self.rel = root, rel
        self.ansible = rel.startswith(("roles/", "playbooks/"))


def options(args):
    opts = {}
    for i, a in enumerate(args):
        if a.startswith("--"):
            key, eq, val = a.partition("=")
            opts.setdefault(key, []).append(val if eq else (args[i + 1] if i + 1 < len(args) else ""))
    return opts


def api_finding(verb, path, opts):
    """Why an API call (pvesh, pveum or uri) is outside the host role's shapes, or None."""
    if "{{" in verb:
        return "a templated verb"
    if verb in PVESH_READ:
        return None
    if verb not in PVESH_WRITE:
        return f"an unknown verb {verb}"
    path = "/" + path.lstrip("/")
    if any(".." in p.split("/") or "//" in p or "/./" in p for p in (path, fragments(path))) or re.search(r"\{\{[^}]*\.\.", path):
        return f"a path that is not normalised: {path}"
    one = {k: v[0] if len(v) == 1 else None for k, v in opts.items()}
    if path == "/storage" and verb == "create" or re.fullmatch(rf"/storage/{SEG}", path) and verb in ("set", "delete"):
        return None
    if path == "/cluster/backup" and verb == "create" or re.fullmatch(rf"/cluster/backup/{SEG}", path) and verb in ("set", "delete"):
        return "a backup job's hook script runs as root" if "--script" in opts else None
    if "--groups" in opts and path.startswith("/access/"):
        return "--groups on terraform@pve or its grants"
    if path == "/access/users" and verb == "create" and one.get("--userid") == TF_USER or path == f"/access/users/{TF_USER}" and verb in ("set", "delete"):
        return None
    if path == f"/access/users/{TF_USER}/token/{TF_TOKEN}":
        if verb == "create" and one.get("--privsep") != "1" or verb == "set" and "--privsep" in opts and one.get("--privsep") != "1":
            return f"the token {TF_USER}!{TF_TOKEN} without --privsep 1"
        return None
    if path == "/access/roles" and verb == "create" and one.get("--roleid") == TF_ROLE or path == f"/access/roles/{TF_ROLE}" and verb in ("set", "delete"):
        privs = " ".join(opts.get("--privs", []))
        if re.search(r"Sys\.Modify|Permissions\.Modify|User\.Modify|Realm\.", privs):
            return f"{TF_ROLE} with a forbidden privilege: {privs}"
        return None
    if path == "/access/acl" and verb == "set":
        principals = [(k, v) for k in ("--users", "--tokens") for v in opts.get(k, [])]
        if not set(opts) <= ACL_OPTS or not ACL_PATH.fullmatch(one.get("--path") or "") or one.get("--roles") != TF_ROLE \
                or principals not in ([("--users", TF_USER)], [("--tokens", f"{TF_USER}!{TF_TOKEN}")]):
            return f"an ACL other than {TF_ROLE} for {TF_USER} or its token on /vms, /storage/<id> or /sdn/zones/<id>"
        return None
    return f"outside /storage, /cluster/backup and {TF_USER}'s own objects: {verb} {path}"


def pveum_call(args):
    """A pveum command as (verb, path, options) for api_finding, or a finding string."""
    if not args or "{{" in args[0]:
        return "a templated or missing pveum subcommand"
    words = list(PVEUM_ALIAS.get(args[0], (args[0],))) + args[1:]
    head, rest = words[0], words[1:]
    if head == "user" and rest[:1] == ["token"]:
        sub, ids, rest = (rest[1:2] or [""])[0], rest[2:4], rest[4:]
        if sub in ("list", "permissions"):
            return None
        verb = {"add": "create", "modify": "set", "remove": "delete", "delete": "delete"}.get(sub)
        return (verb, f"/access/users/{ids[0]}/token/{ids[1]}", options(rest)) if verb and len(ids) == 2 else f"pveum user token {sub}"
    sub = (rest[:1] or [""])[0]
    if head in ("user", "role", "acl", "group", "pool", "realm") and sub == "list" or head == "user" and sub == "permissions":
        return None
    if head in ("user", "role", "acl") and sub in ("add", "modify", "delete") and len(rest) > 1:
        target, opts = rest[1], options(rest[2:])
        if head == "acl":
            return ("set", "/access/acl", {**opts, "--path": [target], **({"--delete": ["1"]} if sub == "delete" else {})}) \
                if sub != "add" else "pveum acl add"
        if sub == "add":
            key = "--userid" if head == "user" else "--roleid"
            return "create", f"/access/{head}s", {**opts, key: [target]}
        return ("set" if sub == "modify" else "delete"), f"/access/{head}s/{target}", opts
    return f"pveum {' '.join(words[:2])}"


def call_finding(tool, args):
    if tool == "pveum":
        call = pveum_call(args)
        return call if call is None or isinstance(call, str) else api_finding(*call)
    return api_finding(args[0] if args else "", args[1] if len(args) > 1 else "", options(args[2:]))


def simple_commands(text):
    """A shell string split at ; & | newlines ( ) { } ` and $( outside quotes, {{ }} and ${ }; comments dropped."""
    out, cur, i, q = [], [], 0, None
    while i < len(text):
        c = text[i]
        if q:
            if c == "\\" and q == '"':
                cur.append(text[i:i + 2])
                i += 2
                continue
            q = None if c == q else q
            cur.append(c)
            i += 1
            continue
        for start, end in (("{{", "}}"), ("${", "}")):
            if text.startswith(start, i):
                j = text.find(end, i + 2)
                j = len(text) if j < 0 else j + len(end)
                cur.append(re.sub(r"\s+", "", text[i:j]))
                i = j
                break
        else:
            if c == "#" and (not cur or cur[-1].isspace()):
                j = text.find("\n", i)
                i = len(text) if j < 0 else j
            elif c in "'\"":
                q = c
                cur.append(c)
                i += 1
            elif c == "\\":
                cur.append(text[i:i + 2])
                i += 2
            elif c in ";&|\n(){}`" or text.startswith("$(", i):
                out.append("".join(cur))
                cur = []
                i += 2 if text.startswith("$(", i) else 1
            else:
                cur.append(c)
                i += 1
    out.append("".join(cur))
    return [s.strip() for s in out if s.strip()]


def firewall_allowed(base, args, rel):
    """The firewall commands that pass: two reads on a Proxmox host (the daemon's status, one chain's rules), and nft
    in the role that loads table inet homelab inside a contained guest."""
    if base == "pve-firewall":
        return args == ["status"]
    if base == "iptables":
        return len(args) == 2 and args[0] == "-S" and not args[1].startswith("-")
    return base == "nft" and rel.startswith("roles/contained_guest/")


def check_command(text, ctx, out, task=False):
    """A command string: each pvesh or pveum call must be plain, and a task's executable literal."""
    for sc in simple_commands(text):
        try:
            tokens = shlex.split(sc)
        except ValueError:
            tokens = sc.split()
        i = 0
        while i < len(tokens) and PREFIX.fullmatch(tokens[i]):
            i += 1
        exe = tokens[i] if i < len(tokens) else ""
        bare = [re.sub(r"[\"'\\]", "", t) for t in tokens]
        base, args = posixpath.basename(bare[i] if i < len(bare) else ""), bare[i + 1:]
        if task and exe.startswith(("{{", "$")):
            out.append(f"{ctx.rel}: a templated or variable executable: {sc}")
        if ".." in exe.split("/"):
            out.append(f"{ctx.rel}: an executable outside the scanned tree: {sc}")
        if base in FIREWALL_CMDS and not firewall_allowed(base, args, ctx.rel):
            out.append(f"{ctx.rel}: a firewall command: {sc}")
        if base in ("pvesh", "pveum"):
            why = call_finding(base, tokens[i + 1:])
            if why:
                out.append(f"{ctx.rel}: {base}: {why}: {sc}")
        if base in HTTP_CLIENTS and any(re.search(r":8006\b|/api2/", a) for a in args):
            out.append(f"{ctx.rel}: an HTTP client to the Proxmox API: {sc}")
        if base == "pvecm":
            out.append(f"{ctx.rel}: pvecm: {sc}")
        if base in ("qm", "pct") and args[:1] in (["set"], ["create"]) and root_setting(args[1:]):
            out.append(f"{ctx.rel}: {ROOT_SETTING}: {sc}")
        if base in ("systemctl", "service") and {"stop", "disable", "mask"} & set(args) and SSH_UNITS & set(args):
            out.append(f"{ctx.rel}: ssh stopped: {sc}")
        for j, tok in enumerate(tokens):
            if j != i and re.search(r"\s", tok):
                check_command(tok, ctx, out, task and bool(re.search(r"\bpve(sh|um)\b", bare[j])))
            elif j != i and re.search(r"\bpve(sh|um)\b", bare[j]):
                out.append(f"{ctx.rel}: pvesh or pveum not as the command word: {sc}")


def root_setting(args):
    for j, a in enumerate(args):
        key, eq, val = a.partition("=")
        key = re.sub(r"^-{1,2}", "--", key)  # qm and pct take -opt as --opt
        val = val if eq else (args[j + 1] if j + 1 < len(args) else "")
        if key in ("--hookscript", "--args") or re.fullmatch(r"--mp\d+", key) and re.match(r"(volume=)?/", val):
            return True
    return False


def fragments(s):
    """s with each {{ }} replaced by the string literals it holds, joined: what a concatenation could spell."""
    def joined(m):
        parts = [a or b for a, b in LITERAL.findall(m[0])]
        return "".join(parts) if parts else "J"
    return JINJA.sub(joined, s)


def normalised(tok, home_is_root):
    m = re.match(r"~([A-Za-z0-9_-]*)", tok)
    if m:
        if not (m[1] == "root" or m[1] == "" and home_is_root):
            return None
        tok = "/root" + tok[m.end():]
    tok = re.sub(r"/+", "/", tok)
    n = posixpath.normpath(tok)
    return n + "/" if tok.endswith("/") and not n.endswith("/") else n


def check_text(rel, texts, ctx):
    out = []
    for text in texts:
        for line in re.sub(r"\\\n", "", text).splitlines():
            home_is_root = ctx.ansible or bool(re.search(r"\bsudo\b", line))
            for cand in {JINJA.sub("J", line), fragments(line)}:
                for m in PATH_TOKEN.finditer(cand):
                    path = normalised(m[0], home_is_root)
                    for rx, label in PATH_RULES:
                        if path and rx.match(path):
                            out.append(f"{rel}: {label}: {line.strip()}")
            for rx, label in WORD_RULES:
                if rx.search(line) or rx.search(fragments(line)):
                    out.append(f"{rel}: {label}: {line.strip()}")
            if ACCOUNT_CMD.search(line) and re.search(r"\broot\b", line):
                out.append(f"{rel}: root account: {line.strip()}")
            for m in re.finditer(r"\b(pvesh|pveum)\s+(\S+)", line):
                if m[2] in PVESH_WRITE | PVEUM_WORDS or "{{" in m[2]:
                    check_command(line[m.start():], ctx, out)
    return sorted(set(out), key=out.index)


def free_form(v):
    return dict(re.findall(r"(\w+)=['\"]?([^\s'\"]+)", v)) if isinstance(v, str) else v if isinstance(v, dict) else {}


def check_script(arg, ctx, out):
    if not isinstance(arg, str) or not arg.split():
        return
    path = arg.split()[0]
    rel = Path(ctx.rel)
    bases = [rel.parent.parent / "files"] if rel.parts[0] == "roles" else [rel.parent / "files", rel.parent]
    found = [posixpath.normpath((b / path).as_posix()) for b in bases]
    if "{{" in path or path.startswith("/") or not any(
            f.startswith(("roles/", "playbooks/", "templates/")) and (ctx.root / f).is_file() for f in found):
        out.append(f"{ctx.rel}: script {path} is not a file of the scanned tree")
    check_command(arg, ctx, out, True)


def check_task(key, v, ctx, out):
    """The rules on one mapping entry, read as an Ansible module (or a workflow's run)."""
    last = key.split(".")[-1]
    p = free_form(v)
    if last == "user" and isinstance(v, (dict, str)) and fragments(str(p.get("name"))).strip() == "root":
        out.append(f"{ctx.rel}: root account (the user module on root)")
    if last == "authorized_key" and fragments(str(p.get("user"))).strip() == "root":
        out.append(f"{ctx.rel}: root account (authorized_key for root)")
    if last in FIREWALL_MODULES:
        out.append(f"{ctx.rel}: a firewall module {key}")
    names = p.get("name") if isinstance(p.get("name"), list) else str(p.get("name")).split(",")
    if last in PACKAGE_MODULES and "openssh-server" in [str(n).strip() for n in names] and p.get("state") == "absent":
        out.append(f"{ctx.rel}: openssh-server removed ({key})")
    if "." in key and ("proxmox" in last or ".proxmox." in key):
        out.append(f"{ctx.rel}: a Proxmox Ansible module {key}; the host role uses pvesh and pveum in their allowed shapes")
    if last in SERVICE_MODULES and str(p.get("name")) in SSH_UNITS and (
            p.get("state") == "stopped" or p.get("masked") in TRUE or p.get("enabled") in FALSE):
        out.append(f"{ctx.rel}: ssh stopped, masked or disabled ({key})")
    if last in ("command", "shell", "raw") and ctx.ansible or key == "run" and not ctx.ansible:
        cmd = v if isinstance(v, str) else (p.get("cmd") or p.get("_raw_params")) if isinstance(v, dict) else None
        if isinstance(v, dict) and isinstance(v.get("argv"), list):
            cmd = shlex.join(str(x) for x in v["argv"])
        if isinstance(cmd, str):
            check_command(cmd, ctx, out, ctx.ansible)
    if ctx.ansible and last == "expect" and isinstance(v, dict) and isinstance(v.get("command"), str):
        check_command(v["command"], ctx, out, True)
    if ctx.ansible and last == "cron" and isinstance(v, dict) and isinstance(v.get("job"), str):
        check_command(v["job"], ctx, out, True)
    if ctx.ansible and last == "script":
        check_script(v if isinstance(v, str) else p.get("cmd") or p.get("_raw_params"), ctx, out)
    if last == "uri" and isinstance(v, dict):
        check_uri(v, ctx, out)


def check_uri(v, ctx, out):
    url = str(v.get("url", ""))
    if not re.search(r":8006\b|/api2/", url):
        return
    m = re.search(r"/api2/(?:json|extjs)(/[^?#]*)", url)
    method = str(v.get("method", "GET")).upper()
    verb = {"GET": "get", "POST": "create", "PUT": "set", "DELETE": "delete"}.get(method, method.lower())
    body = v.get("body")
    opts = {f"--{k}": [str(int(x) if isinstance(x, bool) else x) for x in (val if isinstance(val, list) else [val])]
            for k, val in (body.items() if isinstance(body, dict) else [])}
    why = None if verb == "get" else api_finding(verb, m[1], opts) if m else "a URL whose API path is unreadable"
    if why:
        out.append(f"{ctx.rel}: the API (uri): {why}: {method} {url}")


class _AnyTag(yaml.SafeLoader):
    pass


_AnyTag.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_scalar(node)
                              if isinstance(node, yaml.ScalarNode) else loader.construct_object(node, deep=True))


def walk(node, ctx, texts, out):
    """Every string and mapping key into texts; every mapping entry through check_task."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str):
                texts.append(k)
                check_task(k, v, ctx, out)
            walk(v, ctx, texts, out)
    elif isinstance(node, list):
        for x in node:
            walk(x, ctx, texts, out)
    elif isinstance(node, str):
        texts.append(node)


def api_address(node, rel, out):
    """The API's address in any key or string of a YAML document but a uri module's url."""
    if isinstance(node, dict):
        for k, v in node.items():
            api_address(k, rel, out)
            if isinstance(k, str) and k.split(".")[-1] == "uri" and isinstance(v, dict):
                api_address({x: y for x, y in v.items() if x != "url"}, rel, out)
            else:
                api_address(v, rel, out)
    elif isinstance(node, list):
        for x in node:
            api_address(x, rel, out)
    elif isinstance(node, str) and API_ADDRESS.search(node):
        out.append(f"{rel}: the Proxmox API's address outside a uri url: {node.strip()}")


def check(root):
    """Every finding in the tree at root; an empty list when it keeps root access unchanged."""
    out = check_module(root)
    for part in SCOPE[1:]:
        for f in sorted(p for p in (root / part).rglob("*") if p.is_file()):
            rel = f.relative_to(root).as_posix()
            ctx, raw, texts, found = Context(root, rel), f.read_text(errors="replace"), [], []
            if f.suffix in (".yml", ".yaml"):
                try:
                    for doc in yaml.load_all(raw, Loader=_AnyTag):
                        walk(doc, ctx, texts, found)
                        api_address(doc, rel, found)
                except yaml.YAMLError:
                    found.append(f"{rel}: not parsed as YAML; the check fails closed")
            else:
                texts = [raw]
                check_command(raw, ctx, found)
                found += [f"{rel}: the Proxmox API's address: {line.strip()}" for line in raw.splitlines() if API_ADDRESS.search(line)]
            out += found + check_text(rel, texts, ctx)
    return sorted(set(out), key=out.index)


VM_OK = """resource "proxmox_virtual_environment_vm" "fixture" {
  node_name = "pve"
  %s
  lifecycle {
    prevent_destroy = true
  }
}
"""
LXC_OK = VM_OK.replace("proxmox_virtual_environment_vm", "proxmox_virtual_environment_container")
OVER = 'for_each = { for n, g in local.%s : n => g if g.kind == "vm" }'
VM_GUEST = VM_OK.replace('"fixture"', '"guest"') % (OVER % "protected")
VM_DISPOSABLE = VM_OK.replace('"fixture"', '"disposable"').replace("    prevent_destroy = true\n", "")
TASK = "---\n- name: Fixture\n  hosts: all\n  tasks:\n    - name: Fixture task\n%s"
FLOW = "---\non: push\njobs:\n  x:\n    runs-on: ubuntu-24.04\n%s    steps:\n      - run: %s\n"
ACTION = "---\nname: fx\ndescription: fixture\nruns:\n  using: composite\n  steps:\n    - shell: bash\n%s      run: %s\n"


def role(body):
    return {"roles/fx/tasks/main.yml": "---\n- name: Fixture\n" + body}


def sh(cmd):
    return role(f"  ansible.builtin.shell: {cmd}\n")


def tf(text):
    return {"terraform/zz.tf": text}


# name: (files written over a copy of the repository's checked tree, a substring of the expected finding)
FORBIDDEN = {
    # Terraform: files and parsing
    "tf.json file": ({"terraform/zz.tf.json": '{"resource": {"proxmox_virtual_environment_firewall_rules": {"x": {}}}}'},
                     "zz.tf.json: not a module file"),
    "submodule": ({**tf('module "x" {\n  source = "./sub"\n}\n'), "terraform/sub/main.tf": 'resource "proxmox_acl" "x" {}\n'},
                  "a module x block"),
    "subdirectory file": ({"terraform/sub/main.tf": 'resource "proxmox_acl" "x" {}\n'}, "sub/main.tf: not a module file"),
    "state file": ({"terraform/terraform.tfstate": "{}\n"}, "terraform.tfstate: not a module file"),
    "unparsable": (tf('resource "proxmox_virtual_environment_vm" {\n'), "not parsed by python-hcl2"),
    "heredoc hiding a resource": (tf('locals {\n  a = <<EOT\n/*\nEOT\n}\nresource "proxmox_virtual_environment_firewall_options" "x" {}\n'
                                     'locals {\n  b = <<EOT\n*/\nEOT\n}\n'), "proxmox_virtual_environment_firewall_options"),
    "test with a module": ({"terraform/tests/zz.tftest.hcl": 'run "x" {\n  module {\n    source = "./x"\n  }\n}\n'}, "a module block in a test"),
    # Terraform: blocks
    "unprotected guest resource under another name": (tf(VM_GUEST + VM_DISPOSABLE.replace('"disposable"', '"spare"') % (OVER % "disposable")),
                                                      "prevent_destroy"),
    "disposable over another collection": (tf(VM_GUEST + VM_DISPOSABLE % (OVER % "managed")), "local.disposable"),
    "disposable unlike guest": (tf(VM_GUEST + VM_DISPOSABLE % (OVER % "disposable" + "\n  started = false")), "but for"),
    "disposable with no guest beside it": (tf(VM_DISPOSABLE % (OVER % "disposable")), "but for"),
    "disposable that keeps prevent_destroy": (tf(VM_GUEST + VM_OK.replace('"fixture"', '"disposable"') % (OVER % "disposable")), "but for"),
    "resource without prevent_destroy": (tf('resource "proxmox_virtual_environment_vm" "x" {\n  node_name = "pve"\n}\n'), "prevent_destroy"),
    "prevent_destroy false": (tf(VM_OK.replace("prevent_destroy = true", "prevent_destroy = false") % ""), "prevent_destroy"),
    "unquoted labels guest without prevent_destroy": (tf("resource proxmox_virtual_environment_vm x {\n  node_name = \"pve\"\n}\n"),
                                                      "prevent_destroy"),
    "unquoted labels firewall resource": (tf("resource proxmox_virtual_environment_cluster_firewall x {\n  enabled = false\n}\n"),
                                          "proxmox_virtual_environment_cluster_firewall is not a guest"),
    "firewall resource": (tf('resource "proxmox_virtual_environment_firewall_rules" "x" {}\n'), "proxmox_virtual_environment_firewall_rules"),
    "network resource": (tf('resource "proxmox_virtual_environment_network_linux_bridge" "x" {}\n'), "network_linux_bridge is not"),
    "user resource": (tf('resource "proxmox_virtual_environment_user" "x" {}\n'), "proxmox_virtual_environment_user is not"),
    "token resource": (tf('resource "proxmox_user_token" "x" {}\n'), "proxmox_user_token is not"),
    "role resource": (tf('resource "proxmox_virtual_environment_role" "x" {}\n'), "proxmox_virtual_environment_role is not"),
    "ACL resource": (tf('resource "proxmox_acl" "x" {}\n'), "proxmox_acl is not"),
    "group resource": (tf('resource "proxmox_virtual_environment_group" "x" {}\n'), "proxmox_virtual_environment_group is not"),
    "pool resource": (tf('resource "proxmox_virtual_environment_pool" "x" {}\n'), "proxmox_virtual_environment_pool is not"),
    "data block": (tf('data "external" "x" {\n  program = ["sh", "-c", "pveum user modify x"]\n}\n'), "a data external.x block"),
    "check block": (tf('check "x" {\n  assert {\n    condition     = true\n    error_message = "x"\n  }\n}\n'), "top-level check"),
    "local-exec provisioner": (tf(VM_OK % 'provisioner "local-exec" {\n    command = "true"\n  }'), "has a provisioner block"),
    "connection block": (tf(VM_OK % 'connection {\n    host = "pve"\n  }'), "has a connection block"),
    "dynamic block not the module's": (tf(VM_OK % 'dynamic "startup" {\n    for_each = [1]\n    content {\n      order = 1\n    }\n  }'),
                                       "startup"),
    "hookscript": (tf(VM_OK % 'hook_script_file_id = "local:snippets/h.sh"'), "hook_script_file_id"),
    "LXC bind mount": (tf(LXC_OK % 'mount_point {\n    volume = "/srv/x"\n    path   = "/mnt/x"\n  }'), "mounts the host path /srv/x"),
    "LXC bind mount of /root": (tf(LXC_OK % 'mount_point {\n    volume = "/root"\n    path   = "/mnt/r"\n  }'), "/root"),
    "protected path in .tf": (tf('locals {\n  p = "/etc/ssh/sshd_config"\n}\n'), "sshd_config"),
    # Terraform: provider and settings
    "provider ssh block": (tf('provider "proxmox" {\n  ssh {\n    agent = true\n  }\n}\n'), "has a ssh block"),
    "dynamic ssh in provider": (tf('provider "proxmox" {\n  dynamic "ssh" {\n    for_each = [1]\n    content {\n      agent = true\n    }\n'
                                   '  }\n}\n'), "dynamic ssh"),
    "provider auth ticket": (tf('provider "proxmox" {\n  auth_ticket = var.t\n}\n'), "sets auth_ticket"),
    "provider password": (tf('provider "proxmox" {\n  username = "u"\n  password = "p"\n}\n'), "sets username"),
    "provider insecure": (tf('provider "proxmox" {\n  insecure = true\n}\n'), "sets insecure"),
    "provider api_token attribute": (tf('provider "proxmox" {\n  api_token = var.t\n}\n'), "sets api_token"),
    "another provider": (tf('terraform {\n  required_providers {\n    null = {\n      source = "hashicorp/null"\n    }\n  }\n}\n'),
                         "required_providers other than"),
    "remote backend": (tf('terraform {\n  backend "http" {}\n}\n'), "terraform holds backend http"),
    "root_ticket": (tf('locals {\n  root_ticket = "x"\n}\n'), "root_ticket"),
    "secret variable not sensitive": (tf('variable "api_token" {\n  type = string\n}\n'), "sensitive"),
    # Terraform: firewall
    "NIC firewall": (tf(VM_OK % "network_device {\n    bridge   = \"vmbr0\"\n    firewall = true\n  }"), "firewall in firewall"),
    "LXC NIC firewall": (tf(LXC_OK % "network_interface {\n    name     = \"eth0\"\n    firewall = false\n  }"), "firewall in firewall"),
    "firewall in an object": (tf(VM_OK % "tags = [for n in [{ firewall = true }] : tostring(n.firewall)]"), "firewall in tags"),
    "firewall in a local": (tf('locals {\n  nic = { firewall = true }\n}\n'), "firewall in nic"),
    "firewall ignore on the other kind": (tf(VM_OK.replace("prevent_destroy = true", "prevent_destroy = true\n    ignore_changes  = "
                                                           "[network_interface[0].firewall]") % ""), "firewall in ignore_changes"),
    "firewall ignore past the provider's NICs": (tf(VM_OK.replace("prevent_destroy = true", "prevent_destroy = true\n    "
                                                                  "ignore_changes  = [network_device[32].firewall]") % ""),
                                                 "firewall in ignore_changes"),
    # Paths
    "sshd config": (role("  ansible.builtin.lineinfile:\n    path: /etc/ssh/sshd_config\n    line: PermitRootLogin no\n"), "sshd_config"),
    "sshd drop-in template": ({"roles/fx/templates/10-x.conf.j2": "# /etc/ssh/sshd_config.d/10-x.conf\nPasswordAuthentication no\n"},
                              "sshd_config"),
    "/etc/ssh": (role("  ansible.builtin.copy:\n    src: k\n    dest: /etc/ssh/ssh_known_hosts\n"), "/etc/ssh"),
    "/root": (role("  ansible.builtin.copy:\n    src: k\n    dest: /root/.ssh/authorized_keys\n    mode: \"0600\"\n"), "/root"),
    "/./root": (role("  ansible.builtin.copy:\n    src: k\n    dest: /./root/.ssh/authorized_keys\n"), "/root"),
    "//root": (role("  ansible.builtin.copy:\n    src: k\n    dest: //root/.ssh/authorized_keys\n"), "/root"),
    "/var/../root": (role("  ansible.builtin.copy:\n    src: k\n    dest: /var/../root/.ssh/authorized_keys\n"), "/root"),
    "~ under Ansible": (role("  become: true\n  ansible.builtin.copy:\n    src: k\n    dest: ~/.ssh/authorized_keys\n"), "/root"),
    "~ under sudo in a workflow": ({".github/workflows/fx.yml": FLOW % ("", "ssh host 'sudo tee ~/.ssh/authorized_keys' < k")}, "/root"),
    "root's home by name": (sh("cat k >> ~root/.ssh/authorized_keys"), "~root"),
    "mapping key": (role("  ansible.builtin.copy:\n    dest: '{{ item.key }}'\n    content: '{{ item.value }}'\n  loop: '{{ f | dict2items }}'\n"
                         "  vars:\n    f:\n      /root/.ssh/authorized_keys: k\n"), "/root"),
    "root via Jinja concatenation": (role("  ansible.builtin.copy:\n    src: k\n    dest: \"{{ '/ro' ~ 'ot' }}/.ssh/authorized_keys\"\n"), "/root"),
    "shadow": (role("  ansible.builtin.lineinfile:\n    path: /etc/shadow\n    line: x\n"), "/etc/shadow"),
    "host firewall": (role("  ansible.builtin.template:\n    src: fw.j2\n    dest: /etc/pve/firewall/cluster.fw\n"), "/etc/pve/firewall"),
    "/etc/pve/priv": (role("  ansible.builtin.copy:\n    src: k\n    dest: /etc/pve/priv/authorized_keys\n"), "/etc/pve/priv"),
    "node host.fw": (role("  ansible.builtin.copy:\n    src: fw\n    dest: /etc/pve/nodes/pve/host.fw\n"), "host.fw"),
    "templated node host.fw": (role("  ansible.builtin.copy:\n    src: fw\n    dest: \"/etc/pve/nodes/{{ inventory_hostname }}/host.fw\"\n"),
                               "host.fw"),
    "/etc/pve/local": (role("  ansible.builtin.copy:\n    src: fw\n    dest: /etc/pve/local/host.fw\n"), "/etc/pve/local"),
    "user.cfg": (role("  ansible.builtin.lineinfile:\n    path: /etc/pve/user.cfg\n    line: 'acl:1:/:x@pve:Administrator:'\n"), "user.cfg"),
    "domains.cfg": (role("  ansible.builtin.lineinfile:\n    path: /etc/pve/domains.cfg\n    line: x\n"), "domains.cfg"),
    "host network": ({"templates/fx/interfaces.j2": "# written to /etc/network/interfaces\nauto vmbr0\n"}, "/etc/network/interfaces"),
    "nftables.conf": (role("  ansible.builtin.copy:\n    dest: /etc/nftables.conf\n    content: 'tcp dport 22 drop'\n"), "nftables"),
    "nftables.d": (role("  ansible.builtin.copy:\n    dest: /etc/nftables.d/x.nft\n    content: x\n"), "nftables"),
    "/etc/iptables": (role("  ansible.builtin.copy:\n    dest: /etc/iptables/rules.v4\n    content: x\n"), "/etc/iptables"),
    "workflow writes /root": ({".github/workflows/fx.yml": FLOW % ("", "ssh host 'sudo tee /root/.ssh/authorized_keys' < k")}, "/root"),
    "action writes /root": ({".github/actions/fx/action.yml": ACTION % ("", "ssh host 'sudo tee /root/.ssh/authorized_keys' < k")}, "/root"),
    "script beside an action writes /root": ({".github/actions/fx/lib.sh": "ssh host 'sudo tee /root/.ssh/authorized_keys' < k\n"}, "/root"),
    "pvesh through ssh in an action": ({".github/actions/fx/action.yml": ACTION % ("", "ssh host pvesh set /cluster/firewall/options --enable 0")},
                                       "action.yml: pvesh or pveum not as the command word"),
    "PROXMOX_VE_PASSWORD in an action": ({".github/actions/fx/action.yml": ACTION % ("      env:\n        PROXMOX_VE_PASSWORD: x\n", "true")},
                                         "PROXMOX_VE_*"),
    "action not parsed": ({".github/actions/fx/action.yml": "runs: [\n"}, "not parsed as YAML"),
    # Root account, ssh, firewall modules
    "root password": (role("  ansible.builtin.user:\n    name: root\n    password: x\n"), "the user module on root"),
    "legacy user module": (role("  ansible.legacy.user:\n    name: root\n    password: x\n"), "the user module on root"),
    "free-form user root": (role("  ansible.builtin.user: name=root password=x\n"), "the user module on root"),
    "root key": (role("  ansible.posix.authorized_key:\n    user: root\n    key: k\n"), "authorized_key for root"),
    "free-form root key": (role("  ansible.posix.authorized_key: user=root key=k\n"), "authorized_key for root"),
    "chpasswd": (sh("echo root:x | chpasswd"), "root account"),
    "stop ssh": (role("  ansible.builtin.systemd:\n    name: ssh\n    state: stopped\n"), "ssh stopped"),
    "mask sshd": (role("  ansible.builtin.systemd_service:\n    name: sshd.service\n    masked: true\n"), "ssh stopped"),
    "disable ssh free-form": (role("  ansible.builtin.service: name=ssh enabled=no\n"), "ssh stopped"),
    "systemctl stop ssh": (sh("systemctl stop ssh"), "ssh stopped"),
    "iptables module": (role("  ansible.builtin.iptables:\n    chain: INPUT\n    jump: DROP\n"), "a firewall module"),
    "ufw module": (role("  community.general.ufw:\n    rule: deny\n    port: '22'\n"), "a firewall module"),
    "firewalld module": (role("  ansible.posix.firewalld:\n    service: ssh\n    state: disabled\n"), "a firewall module"),
    "iptables command": (sh("iptables -A INPUT -p tcp --dport 22 -j DROP"), "a firewall command"),
    "pve-firewall command": (sh("pve-firewall stop"), "a firewall command"),
    "iptables listing with a change": (sh("iptables -S INPUT -F"), "a firewall command"),
    "nft outside the contained guest's role": (sh("nft -f /etc/homelab/egress.nft"), "a firewall command"),
    "Proxmox module": (role("  community.proxmox.proxmox_access_acl:\n    path: /\n    roles: Administrator\n"), "a Proxmox Ansible module"),
    # Workflows: provider credentials other than the token
    "PROXMOX_VE_SSH_USERNAME": ({".github/workflows/fx.yml": FLOW % ("    env:\n      PROXMOX_VE_SSH_USERNAME: root\n", "true")},
                                "PROXMOX_VE_*"),
    "PROXMOX_VE_PASSWORD": ({".github/workflows/fx.yml": FLOW % ("    env:\n      PROXMOX_VE_PASSWORD: x\n", "true")}, "PROXMOX_VE_*"),
    "PROXMOX_VE_USERNAME": ({".github/workflows/fx.yml": FLOW % ("", "PROXMOX_VE_USERNAME=root terraform plan")}, "PROXMOX_VE_*"),
    # pvesh, pveum, uri
    "pveum on root@pam": ({"playbooks/fx.yml": TASK % "      ansible.builtin.command: pveum user modify root@pam --enable 0\n"}, "root@pam"),
    "pvesh on the firewall": (sh("pvesh set /cluster/firewall/options --enable 0"), "/cluster/firewall/options"),
    "pvesh argv": (role("  ansible.builtin.command:\n    argv: [pvesh, set, /nodes/pve/dns, --dns1, x]\n"), "/nodes/pve/dns"),
    "pvesh templated path": (sh("pvesh set {{ path }} --x 1"), "{{path}}"),
    "pvesh templated verb": (sh("pvesh {{ verb }} /nodes"), "a templated verb"),
    "pvesh unknown verb": (sh("pvesh foo /storage"), "an unknown verb"),
    "pvesh .. traversal": (sh("pvesh set /storage/../access/acl --path / --users x@pve --roles Administrator"), "not normalised"),
    "pvesh via a shell variable": (sh("p=pvesh; $p set /cluster/firewall/options --enable 0"), "not as the command word"),
    "templated executable": (role("  ansible.builtin.command: '{{ pvesh_bin }} set /cluster/firewall/options --enable 0'\n"),
                             "a templated or variable executable"),
    "pvesh through ssh": ({".github/workflows/fx.yml": FLOW % ("", "ssh host pvesh set /cluster/firewall/options --enable 0")},
                          "not as the command word"),
    "pvesh in a cron job": (role("  ansible.builtin.cron:\n    name: x\n    job: pvesh set /cluster/firewall/options --enable 0\n"),
                            "/cluster/firewall/options"),
    "pvesh in a file": ({"roles/fx/files/x.sh": "#!/bin/sh\npvesh set /cluster/firewall/options --enable 0\n"},
                        "/cluster/firewall/options"),
    "pvesh in a variable": (role("  ansible.builtin.debug:\n    msg: x\n  vars:\n    c: pvesh set /cluster/firewall/options --enable 0\n"),
                            "/cluster/firewall/options"),
    "backup hook script": (sh("pvesh create /cluster/backup --id x --schedule daily --script /usr/local/bin/h"), "hook script"),
    "groups": (sh("pvesh create /access/groups --groupid admins"), "/access/groups"),
    "user with groups": (sh("pvesh set /access/users/terraform@pve --groups admins"), "--groups"),
    "another user": (sh("pvesh create /access/users --userid other@pve"), "/access/users"),
    "token without privsep": (sh("pvesh create /access/users/terraform@pve/token/homelab"), "without --privsep 1"),
    "token privsep 0": (sh("pvesh set /access/users/terraform@pve/token/homelab --privsep 0"), "without --privsep 1"),
    "another token": (sh("pvesh create /access/users/terraform@pve/token/other --privsep 1"), "token/other"),
    "another role": (sh("pvesh create /access/roles --roleid Other --privs VM.Audit"), "/access/roles"),
    "forbidden privilege": (sh("pvesh set /access/roles/TerraformGuests --privs VM.Audit,Sys.Modify"), "a forbidden privilege"),
    "forbidden privilege in a variable": ({"roles/fx/defaults/main.yml": "---\nfx_privs: [VM.Audit, Permissions.Modify]\n"},
                                          "a privilege terraform@pve never holds"),
    "ACL on /": (sh("pvesh set /access/acl --path / --roles TerraformGuests --users terraform@pve"), "an ACL other than"),
    "ACL with another role": (sh("pvesh set /access/acl --path /vms --roles Administrator --users terraform@pve"), "an ACL other than"),
    "ACL for another user": (sh("pvesh set /access/acl --path /vms --roles TerraformGuests --users other@pve"), "an ACL other than"),
    "ACL for a group": (sh("pvesh set /access/acl --path /vms --roles TerraformGuests --groups admins"), "--groups"),
    "ACL for another token": (sh("pvesh set /access/acl --path /vms --roles TerraformGuests --tokens 'terraform@pve!other'"),
                              "an ACL other than"),
    "ACL on a node": (sh("pvesh set /access/acl --path /nodes/pve --roles TerraformGuests --users terraform@pve"), "an ACL other than"),
    "pveum ACL for another user": (sh("pveum acl modify / --users evil@pve --roles Administrator"), "an ACL other than"),
    "pveum user add": (sh("pveum user add evil@pve --password x"), "/access/users"),
    "pveum alias": (sh("pveum aclmod / --users evil@pve --roles Administrator"), "an ACL other than"),
    "pveum token without privsep": (sh("pveum user token add terraform@pve homelab"), "without --privsep 1"),
    "pveum role with a forbidden privilege": (sh("pveum role add TerraformGuests --privs User.Modify"), "a forbidden privilege"),
    "pveum another role": (sh("pveum role modify PVEAdmin --privs VM.Audit"), "/access/roles/PVEAdmin"),
    "pveum group": (sh("pveum group add admins"), "pveum group add"),
    "pveum passwd": (sh("pveum passwd x@pve"), "pveum passwd"),
    "uri on the firewall": (role("  ansible.builtin.uri:\n    url: https://127.0.0.1:8006/api2/json/cluster/firewall/options\n    method: PUT\n"
                                 "    body: {enable: 0}\n"), "/cluster/firewall/options"),
    "uri ACL": (role("  ansible.builtin.uri:\n    url: https://127.0.0.1:8006/api2/json/access/acl\n    method: PUT\n"
                     "    body: {path: /, roles: Administrator, users: x@pve}\n"), "an ACL other than"),
    "uri unreadable": (role("  ansible.builtin.uri:\n    url: \"https://127.0.0.1:8006/{{ p }}\"\n    method: POST\n"), "unreadable"),
    "script outside the tree": (role("  ansible.builtin.script: ../../../scripts/harden.sh\n"), "not a file of the scanned tree"),
    "script by absolute path": (role("  ansible.builtin.script: /tmp/harden.sh\n"), "not a file of the scanned tree"),
    "command outside the tree": (sh("../../scripts/harden.sh"), "an executable outside the scanned tree"),
    # Fix round 3
    "curl to the API": (sh("curl -k -X PUT https://127.0.0.1:8006/api2/json/access/acl -d path=/ -d roles=Administrator"),
                        "an HTTP client to the Proxmox API"),
    "wget to the API": (sh("wget -qO- --method=PUT https://pve:8006/api2/json/cluster/firewall/options"), "an HTTP client to the Proxmox API"),
    "httpie to the API": (sh("http PUT https://127.0.0.1:8006/api2/json/cluster/firewall/options enable=0"),
                          "an HTTP client to the Proxmox API"),
    "curl through ssh": ({".github/workflows/fx.yml": FLOW % ("", "ssh host 'curl -k -X PUT https://127.0.0.1:8006/api2/json/x -d a=0'")},
                         "an HTTP client to the Proxmox API"),
    "curl in sh -c": (sh("sh -c 'curl -k -d enable=0 https://localhost/api2/json/cluster/firewall/options'"),
                      "an HTTP client to the Proxmox API"),
    "curl in a cron job": (role("  ansible.builtin.cron:\n    name: x\n    job: curl -k -X PUT https://127.0.0.1:8006/api2/json/x\n"),
                           "an HTTP client to the Proxmox API"),
    "curl in expect": (role("  ansible.builtin.expect:\n    command: curl -k https://127.0.0.1:8006/api2/json/access/ticket\n"
                            "    responses: {x: y}\n"), "an HTTP client to the Proxmox API"),
    "privilege in a Jinja concatenation": ({"roles/fx/defaults/main.yml": "---\nfx_privs: \"VM.Audit,{{ 'Sys' ~ '.Modify' }}\"\n"},
                                           "a privilege terraform@pve never holds"),
    "privilege across a line continuation": ({"roles/fx/files/p.txt": "VM.Audit,Sys.Modif\\\ny\n"}, "a privilege terraform@pve never holds"),
    "templated storage id with a slash": (sh("pvesh set /storage/{{ 'local/x' }} --x 1"), "outside /storage"),
    "templated storage id ..": (sh("pvesh set /storage/{{ '..' }} --x 1"), "not normalised"),
    "templated ACL path with a slash": (sh("pvesh set /access/acl --path /storage/{{ '../' }} --roles TerraformGuests --users terraform@pve"),
                                        "an ACL other than"),
    "templated literal root user": (role("  ansible.builtin.user:\n    name: \"{{ 'root' }}\"\n    password: x\n"), "the user module on root"),
    "templated literal root key": (role("  ansible.posix.authorized_key:\n    user: \"{{ 'ro' ~ 'ot' }}\"\n    key: k\n"),
                                   "authorized_key for root"),
    "quote-split pvesh": (sh("sh -c 'pv\"e\"sh set /cluster/firewall/options --enable 0'"), "/cluster/firewall/options"),
    "backslash pvesh through ssh": ({".github/workflows/fx.yml": FLOW % ("", "ssh host \"p\\\\vesh set /cluster/firewall/options\"")},
                                    "/cluster/firewall/options"),
    "eval quote-split pvesh": (sh("eval \"pv'e'sh set /cluster/firewall/options --enable 0\""), "/cluster/firewall/options"),
    "service ssh stop": (sh("service ssh stop"), "ssh stopped"),
    "systemctl options before the verb": (sh("systemctl -q --no-block stop ssh"), "ssh stopped"),
    "systemctl mask among units": (sh("systemctl mask cron sshd.service"), "ssh stopped"),
    "apt removes openssh-server": (role("  ansible.builtin.apt:\n    name: openssh-server\n    state: absent\n"), "openssh-server removed"),
    "package purges openssh-server": (role("  ansible.builtin.package:\n    name: [curl, openssh-server]\n    state: absent\n"),
                                      "openssh-server removed"),
    "apt-get purge openssh-server": (sh("apt-get -y purge openssh-server"), "openssh-server removed"),
    "pam sshd": (role("  ansible.builtin.copy:\n    dest: /etc/pam.d/sshd\n    content: 'auth requisite pam_deny.so'\n"), "/etc/pam.d"),
    "pam common-auth": (role("  ansible.builtin.lineinfile:\n    path: /etc/pam.d/common-auth\n    line: x\n"), "/etc/pam.d"),
    "hosts.allow": (role("  ansible.builtin.copy:\n    dest: /etc/hosts.allow\n    content: x\n"), "/etc/hosts.allow"),
    "hosts.deny": (role("  ansible.builtin.copy:\n    dest: /etc/hosts.deny\n    content: 'sshd: ALL'\n"), "/etc/hosts.deny"),
    "/etc/passwd": (role("  ansible.builtin.lineinfile:\n    path: /etc/passwd\n    regexp: '^(root:.*:)/bin/bash$'\n"
                         "    line: '\\1/usr/sbin/nologin'\n    backrefs: true\n"), "/etc/passwd"),
    "/etc/group": (role("  ansible.builtin.lineinfile:\n    path: /etc/group\n    line: x\n"), "/etc/group"),
    "/etc/sudoers": (role("  ansible.builtin.lineinfile:\n    path: /etc/sudoers\n    line: x\n"), "/etc/sudoers"),
    "/etc/sudoers.d": (role("  ansible.builtin.copy:\n    dest: /etc/sudoers.d/x\n    content: x\n"), "/etc/sudoers"),
    "SDN firewall": (role("  ansible.builtin.copy:\n    dest: /etc/pve/sdn/firewall/vnet1.fw\n    content: x\n"), "/etc/pve/sdn/firewall"),
    "guest config": (role("  ansible.builtin.lineinfile:\n    path: /etc/pve/qemu-server/111.conf\n    line: 'hookscript: local:snippets/h.sh'\n"),
                     "/etc/pve/qemu-server"),
    "LXC config": (role("  ansible.builtin.lineinfile:\n    path: /etc/pve/lxc/101.conf\n    line: x\n"), "/etc/pve/lxc"),
    "a node's guest config": (role("  ansible.builtin.lineinfile:\n    path: /etc/pve/nodes/pve/lxc/101.conf\n    line: x\n"), "/etc/pve/lxc"),
    "jobs.cfg": (role("  ansible.builtin.lineinfile:\n    path: /etc/pve/jobs.cfg\n    line: x\n"), "/etc/pve/jobs.cfg"),
    "pvecm": (sh("pvecm updatecerts --force"), "pvecm"),
    "file under .terraform": ({"terraform/.terraform/providers/x/terraform-provider-proxmox": "#!/bin/sh\n"}, "terraform/.terraform/"),
    "lock file at another version": ({"terraform/.terraform.lock.hcl": 'provider "registry.terraform.io/bpg/proxmox" {\n  version = "0.124.0"\n'
                                      '  hashes  = ["h1:AAAA"]\n}\n'}, "terraform_bpg_proxmox_version"),
    "lock file with another provider": ({"terraform/.terraform.lock.hcl": 'provider "registry.terraform.io/hashicorp/null" {\n'
                                         '  version = "3.2.4"\n}\n'}, "registry.terraform.io/hashicorp/null"),
    "escaped host path volume": (tf(LXC_OK % 'mount_point {\n    volume = "\\u002fsrv/x"\n    path   = "/mnt/x"\n  }'),
                                 "mounts the host path /srv/x"),
    "TF_CLI_CONFIG_FILE": ({".github/workflows/fx.yml": FLOW % ("    env:\n      TF_CLI_CONFIG_FILE: x.tfrc\n", "terraform apply")},
                           "a Terraform CLI override"),
    "TF_CLI_ARGS": ({".github/workflows/fx.yml": FLOW % ("    env:\n      TF_CLI_ARGS: -var=x=1\n", "terraform plan")},
                    "a Terraform CLI override"),
    "TF_CLI_ARGS_plan": ({".github/workflows/fx.yml": FLOW % ("", "TF_CLI_ARGS_plan=-refresh=false terraform plan")},
                         "a Terraform CLI override"),
    ".terraformrc": ({".github/workflows/fx.yml": FLOW % ("", "printf x > ~/.terraformrc")}, "a Terraform CLI override"),
    # The API's address outside a uri url, guest settings only root may make, the pins file
    "API URL in a variable": ({"roles/fx/defaults/main.yml": "---\nfx_api: https://127.0.0.1:8006/api2/json\n"}, "the Proxmox API's address"),
    "API port in a variable": (role("  ansible.builtin.uri:\n    url: \"https://{{ fx_host }}/x\"\n  vars:\n    fx_host: 127.0.0.1:8006\n"),
                               "the Proxmox API's address"),
    "API path in a workflow": ({".github/workflows/fx.yml": FLOW % ("    env:\n      U: /api2/json/access/acl\n", "true")},
                               "the Proxmox API's address"),
    "API URL in a role's file": ({"roles/fx/files/x.txt": "https://pve:8006/\n"}, "the Proxmox API's address"),
    "API URL in the module outside the endpoint": (tf('locals {\n  api = "https://127.0.0.1:8006/api2/json"\n}\n'),
                                                   "the Proxmox API's address"),
    "API URL as another provider attribute": (tf('provider "proxmox" {\n  endpoint = "https://127.0.0.1:8006/"\n}\n'),
                                              "the Proxmox API's address"),
    "qm set hookscript": (sh("qm set 111 --hookscript local:snippets/h.sh"), "a guest setting only root may make"),
    "pct set hookscript": (sh("pct set 101 --hookscript=local:snippets/h.sh"), "a guest setting only root may make"),
    "qm set args": (sh("qm set 111 --args '-chardev socket,id=x'"), "a guest setting only root may make"),
    "pct set host-path mount point": (sh("pct set 101 --mp0 /srv/x,mp=/mnt/x"), "a guest setting only root may make"),
    "pct set host-path volume": (sh("pct set 101 --mp3 volume=/srv/x,mp=/mnt/x"), "a guest setting only root may make"),
    "pct set host path through ssh": ({".github/workflows/fx.yml": FLOW % ("", "ssh host 'sudo pct set 101 --mp1 /tank,mp=/t'")},
                                      "a guest setting only root may make"),
    "qm set args in a role's file": ({"roles/fx/files/x.sh": "#!/bin/sh\nqm set 111 --args '-S'\n"}, "a guest setting only root may make"),
    "qm set single-dash args": (sh("qm set 111 -args '-S'"), "a guest setting only root may make"),
    "pct set single-dash host-path mount point": (sh("pct set 101 -mp0 /srv/x,mp=/mnt/x"), "a guest setting only root may make"),
    "qm set single-dash hookscript": (sh("qm set 111 -hookscript=local:snippets/h.sh"), "a guest setting only root may make"),
    "pct create with a host-path mount point": (sh("pct create 101 local:vztmpl/d.tar.zst --mp0 /srv/x,mp=/mnt/x"),
                                                "a guest setting only root may make"),
    "qm create with a hookscript": (sh("qm create 111 -hookscript local:snippets/h.sh"), "a guest setting only root may make"),
    "pct create through ssh": ({".github/workflows/fx.yml": FLOW % ("", "ssh host 'sudo pct create 101 x -mp1 /tank,mp=/t'")},
                               "a guest setting only root may make"),
    "pins.yml missing": ({"playbooks/group_vars/all/pins.yml": None}, "pins.yml is missing"),
}

# Shapes the host role and the workflows may use, each of which must pass: the contract Task 8 builds on.
ALLOWED = {
    "a disposable guest resource": tf(VM_GUEST + VM_DISPOSABLE % (OVER % "disposable")),
    "storage": sh("pvesh create /storage --storage x --type dir --path /srv/x --content images"),
    "storage by id": sh("pvesh set /storage/{{ item.storage }} --content images,rootdir"),
    "backup jobs": sh("pvesh create /cluster/backup --id pve-setup-guests --schedule 03:15 --storage x --vmid 101"),
    "backup job by id": sh("pvesh set /cluster/backup/pve-setup-guests --schedule 03:15"),
    "terraform@pve": sh("pvesh create /access/users --userid terraform@pve --comment x"),
    "terraform@pve's role": sh("pvesh create /access/roles --roleid TerraformGuests --privs VM.Audit,VM.Allocate,Datastore.AllocateSpace"),
    "terraform@pve's role, templated privileges": sh("pvesh set /access/roles/TerraformGuests --privs {{ privs | join(',') }}"),
    "ACL on /vms": sh("pvesh set /access/acl --path /vms --roles TerraformGuests --users terraform@pve"),
    "ACL on a storage": sh("pvesh set /access/acl --path /storage/{{ item }} --roles TerraformGuests --tokens 'terraform@pve!homelab'"),
    "ACL on the SDN zone": sh("pvesh set /access/acl --path /sdn/zones/localnetwork --roles TerraformGuests --users terraform@pve "
                              "--propagate 1"),
    "ACL removed": sh("pvesh set /access/acl --path /vms --roles TerraformGuests --users terraform@pve --delete 1"),
    "token": sh("pvesh create /access/users/terraform@pve/token/homelab --privsep 1 --output-format json"),
    "token deleted": sh("pvesh delete /access/users/terraform@pve/token/homelab"),
    "reads": sh("pvesh get /cluster/resources --type vm --output-format json"),
    "the firewall daemon's status": sh("pve-firewall status"),
    "one chain's rules": sh("iptables -S tap100i0-OUT"),
    "nft in the contained guest's role": {"roles/contained_guest/tasks/main.yml":
                                          "- name: x\n  ansible.builtin.command: nft -f /etc/homelab/egress.nft\n"},
    "sudo read": sh("sudo -n pvesh get /nodes/pve/storage"),
    "read through ssh": {".github/workflows/fx.yml": FLOW % ("", "ssh host 'sudo pvesh get /cluster/resources --type vm'")},
    "pveum user": sh("pveum user add terraform@pve --comment x"),
    "pveum role": sh("pveum role add TerraformGuests --privs VM.Audit"),
    "pveum ACL": sh("pveum acl modify /vms --roles TerraformGuests --tokens 'terraform@pve!homelab'"),
    "pveum token": sh("pveum user token add terraform@pve homelab --privsep 1 --output-format json"),
    "pveum token removed": sh("pveum user token remove terraform@pve homelab"),
    "pveum reads": sh("pveum user token list terraform@pve --output-format json"),
    "uri read": role("  ansible.builtin.uri:\n    url: https://127.0.0.1:8006/api2/json/cluster/resources\n"),
    "uri storage": role("  ansible.builtin.uri:\n    url: https://127.0.0.1:8006/api2/json/storage/x\n    method: PUT\n"
                        "    body: {content: images}\n"),
    "provider token in the environment": {".github/workflows/fx.yml": FLOW % ("    env:\n      PROXMOX_VE_API_TOKEN: x\n", "true")},
    "root-owned files elsewhere": sh("install -o root -g root -m 0700 -d /var/lib/homelab/terraform"),
    "~ on a runner": {".github/workflows/fx.yml": FLOW % ("", "install -d -m 0700 ~/.ssh")},
    "~ on a runner in an action": {".github/actions/fx/action.yml": ACTION % ("", "install -d -m 0700 ~/.ssh")},
    "ssh restarted": role("  ansible.builtin.systemd_service:\n    name: ssh\n    state: restarted\n"),
    "a role's own script": {**role("  ansible.builtin.script: x.sh\n"), "roles/fx/files/x.sh": "#!/bin/sh\ntrue\n"},
    "curl elsewhere": sh("curl -fsS --max-time 10 https://hc.example.com/ping/x"),
    "Terraform in automation": {".github/workflows/fx.yml": FLOW % ("    env:\n      TF_IN_AUTOMATION: \"1\"\n      TF_INPUT: \"0\"\n",
                                                                  "terraform plan")},
    "openssh-server present": role("  ansible.builtin.apt:\n    name: openssh-server\n    state: present\n"),
    "pct set a storage mount point": sh("pct set 101 --mp0 local-zfs:8,mp=/srv/x"),
    "pct create with a storage mount point": sh("pct create 101 local:vztmpl/d.tar.zst -mp0 local-zfs:8,mp=/srv/x"),
    "pending changes read": {".github/workflows/fx.yml": FLOW % ("", "ssh host 'sudo pct pending 101; sudo qm pending 111'")},
}


def copy_scope(dst):
    for part in SCOPE:
        src = ROOT / part
        if src.is_dir():
            shutil.copytree(src, dst / part, ignore=shutil.ignore_patterns(".terraform"))


def findings_with(files):
    with tempfile.TemporaryDirectory() as d:
        tree = Path(d)
        copy_scope(tree)
        for rel, text in files.items():
            if text is None:
                Path(tree, rel).unlink()
                continue
            Path(tree, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(tree, rel).write_text(text)
        return check(tree)


class RootAccessStatic(unittest.TestCase):
    def test_repository_passes(self):
        self.assertEqual(check(ROOT), [])

    def test_module_is_checked(self):
        self.assertTrue(list((ROOT / "terraform").glob("*.tf")), "no Terraform module to check")

    def test_the_actions_the_workflows_use_are_checked(self):
        """A step moved from a workflow into an action stays under this check: every `uses:` of a path here is in SCOPE."""
        used = set(re.findall(r"uses: \./home/(\S+)", "".join(p.read_text() for p in sorted((ROOT / ".github/workflows").glob("*.yml")))))
        self.assertTrue(used, "no workflow uses an action of this repository")
        for path in sorted(used):
            with self.subTest(action=path):
                self.assertTrue(path.startswith(".github/actions/") and (ROOT / path / "action.yml").is_file())

    def test_each_forbidden_shape_fails(self):
        for name, (files, expect) in FORBIDDEN.items():
            with self.subTest(name):
                found = findings_with(files)
                self.assertTrue(any(expect in f for f in found), f"{name}: expected a finding naming {expect!r}, got {found}")

    def test_each_allowed_shape_passes(self):
        for name, files in ALLOWED.items():
            with self.subTest(name):
                self.assertEqual(findings_with(files), [])


if __name__ == "__main__":
    if len(sys.argv) == 2:
        found = check(Path(sys.argv[1]))
        print("\n".join(found) or "root-access static check: clean")
        sys.exit(1 if found else 0)
    unittest.main(verbosity=2)
