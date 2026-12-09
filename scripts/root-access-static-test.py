#!/usr/bin/env python3
"""Root access on a Proxmox host is never changed by this repository's automation (spec 5.6, statically). The Terraform
module owns guests only: each guest resource has prevent_destroy, no other resource type, no provider ssh block or ticket
or credential, no firewall attribute, every secret-shaped variable sensitive. No role, playbook, template or workflow
touches sshd's configuration, /root, the root account, root@pam, /etc/pve/firewall/ or /etc/network/interfaces, or runs
pvesh to change anything outside /storage, /cluster/backup and terraform@pve's user, role, token and ACL entries.
Run with no argument: the repository passes and every forbidden fixture fails; with a directory: checks that tree."""
import re
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCOPE = ("terraform", "roles", "playbooks", "templates", ".github/workflows")
GUEST_TYPES = {"proxmox_virtual_environment_container", "proxmox_virtual_environment_vm"}
SECRET_NAME = re.compile(r"token|secret|password|passwd|passphrase|credential|ticket|otp|private|key", re.I)
PROVIDER_AUTH = ("auth_ticket", "api_token", "csrf_prevention_token", "otp", "password", "username")
BLOCK = re.compile(r'([A-Za-z_][\w-]*)((?:\s+"[^"\n]*")*)\s*\{')
PATHS = [(re.compile(r"sshd_config"), "sshd_config"), (re.compile(r"(?<![\w.~/-])/root(?![\w.-])"), "/root"),
         (re.compile(r"~root\b"), "~root"), (re.compile(r"/etc/shadow"), "/etc/shadow"), (re.compile(r"root@pam"), "root@pam"),
         (re.compile(r"/etc/pve/firewall"), "/etc/pve/firewall"), (re.compile(r"/etc/network/interfaces"), "/etc/network/interfaces")]
ACCOUNT_CMD = re.compile(r"(?<![\w/.-])(chpasswd|passwd|usermod|chage|chsh|chfn)\b")
USER_MODULES = {"user", "ansible.builtin.user"}
KEY_MODULES = {"authorized_key", "ansible.posix.authorized_key"}
PVESH_READ = {"get", "ls", "usage", "help"}
PVESH_WRITE = {"create", "set", "delete"}
TF_USER, TF_ROLE = "terraform@pve", "TerraformGuests"


def strip_hcl_comments(text):
    out, i, in_str = [], 0, False
    while i < len(text):
        c = text[i]
        if in_str:
            out.append(text[i:i + 2] if c == "\\" else c)
            i += 2 if c == "\\" else 1
            in_str = c != '"'
            continue
        if c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = len(text) if j < 0 else j + 2
        else:
            in_str = c == '"'
            out.append(c)
            i += 1
    return "".join(out)


def blocks(text):
    """Top-level blocks of comment-free HCL: (type, labels, body)."""
    found, i, depth, in_str = [], 0, 0, False
    while i < len(text):
        c = text[i]
        if in_str:
            i += 2 if c == "\\" else 1
            in_str = c != '"'
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif depth == 0 and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_-")):
            m = BLOCK.match(text, i)
            if m:
                start = j = m.end()
                level, s = 1, False
                while j < len(text) and level:
                    ch = text[j]
                    if s:
                        j += 2 if ch == "\\" else 1
                        s = ch != '"'
                        continue
                    s = ch == '"'
                    level += {"{": 1, "}": -1}.get(ch, 0)
                    j += 1
                found.append((m[1], re.findall(r'"([^"]*)"', m[2]), text[start:j - 1]))
                i = j
                continue
        i += 1
    return found


def check_module(root):
    out = []
    for tf in sorted((root / "terraform").glob("*.tf")):
        rel, text = tf.relative_to(root), strip_hcl_comments(tf.read_text())
        if re.search(r'\bfirewall\b\s*[={]|"firewall"', text):
            out.append(f"{rel}: a firewall attribute or block; Terraform never sets a guest's firewall")
        if "root_ticket" in text:
            out.append(f"{rel}: root_ticket; the provider authenticates with the API token only")
        for kind, labels, body in blocks(text):
            name = ".".join(labels)
            if kind == "resource" and labels[0] not in GUEST_TYPES:
                out.append(f"{rel}: resource {labels[0]} is not a guest resource; Terraform owns guests only")
            elif kind == "resource":
                life = [b for k, _, b in blocks(body) if k == "lifecycle"]
                if not any(re.search(r"\bprevent_destroy\s*=\s*true\b", b) for b in life):
                    out.append(f"{rel}: resource {name} lacks lifecycle prevent_destroy = true")
            elif kind == "provider":
                if any(k == "ssh" for k, _, _ in blocks(body)) or re.search(r"\bssh\s*=", body):
                    out.append(f"{rel}: provider {name} has an ssh block; it would need root's SSH key")
                for attr in PROVIDER_AUTH:
                    if re.search(rf"\b{attr}\s*=", body):
                        out.append(f"{rel}: provider {name} sets {attr}; auth comes only from PROXMOX_VE_API_TOKEN")
            elif kind == "variable" and SECRET_NAME.search(name) and not re.search(r"\bsensitive\s*=\s*true\b", body):
                out.append(f"{rel}: variable {name} can carry a secret and is not sensitive = true")
    return out


class _AnyTag(yaml.SafeLoader):
    pass


_AnyTag.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_scalar(node)
                              if isinstance(node, yaml.ScalarNode) else loader.construct_object(node, deep=True))


def strings(node, out, accounts):
    """Every string of a YAML document (an argv list joined), and the user/key tasks on root."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in USER_MODULES and isinstance(v, dict) and str(v.get("name")) == "root":
                accounts.append("ansible user root")
            if k in KEY_MODULES and isinstance(v, dict) and str(v.get("user")) == "root":
                accounts.append("authorized_key for root")
            strings(v, out, accounts)
    elif isinstance(node, list):
        if node and all(isinstance(x, (str, int)) for x in node):
            out.append(" ".join(str(x) for x in node))
        for x in node:
            strings(x, out, accounts)
    elif isinstance(node, str):
        out.append(node)


def pvesh_finding(tokens):
    """Why a pvesh call is outside what the host role may change, or None."""
    if not tokens:
        return None
    verb, path, args = tokens[0], tokens[1] if len(tokens) > 1 else "", tokens[2:]
    if verb in PVESH_READ:
        return None
    if verb not in PVESH_WRITE:
        return "a templated pvesh verb" if "{{" in verb else None
    opts = {}
    for a, b in zip(args, args[1:]):
        if a.startswith("--"):
            opts.setdefault(a, []).append(b)
    if re.fullmatch(r"/(storage|cluster/backup)(/[^\s{]*)?", path) or path.startswith(("/storage/", "/cluster/backup/")):
        return None
    if path == f"/access/users/{TF_USER}" or path.startswith(f"/access/users/{TF_USER}/"):
        return None
    if path == f"/access/roles/{TF_ROLE}" or (path == "/access/users" and opts.get("--userid") == [TF_USER]) \
            or (path == "/access/roles" and opts.get("--roleid") == [TF_ROLE]):
        return None
    if path == "/access/acl" and "--groups" not in opts and (opts.get("--users") or opts.get("--tokens")) \
            and all(u == TF_USER for u in opts.get("--users", [])) and all(t.startswith(f"{TF_USER}!") for t in opts.get("--tokens", [])):
        return None
    return f"pvesh outside /storage, /cluster/backup and {TF_USER}'s own objects: {path}"


def check_text(rel, texts, accounts):
    out = [f"{rel}: root account ({a})" for a in accounts]
    for text in texts:
        for line in re.sub(r"\\\n\s*", " ", text).splitlines():
            for rx, label in PATHS:
                if rx.search(line):
                    out.append(f"{rel}: {label}: {line.strip()}")
            if ACCOUNT_CMD.search(line) and re.search(r"\broot\b", line):
                out.append(f"{rel}: root account: {line.strip()}")
            for m in re.finditer(r"\bpvesh\b", line):
                rest = re.sub(r"\{\{.*?\}\}", lambda j: re.sub(r"\s+", "", j[0]), line[m.end():])
                try:
                    tokens = shlex.split(rest, comments=True)
                except ValueError:
                    tokens = rest.split()
                why = pvesh_finding(tokens)
                if why:
                    out.append(f"{rel}: {why}: {line.strip()}")
    return out


def check(root):
    """Every finding in the tree at root; an empty list when it keeps root access unchanged."""
    out = check_module(root)
    for part in SCOPE[1:]:
        for f in sorted(p for p in (root / part).rglob("*") if p.is_file()):
            rel, raw, accounts, texts = f.relative_to(root), f.read_text(errors="replace"), [], []
            if f.suffix in (".yml", ".yaml"):
                try:
                    for doc in yaml.load_all(raw, Loader=_AnyTag):
                        strings(doc, texts, accounts)
                except yaml.YAMLError:
                    texts = [raw]
            else:
                texts = [raw]
            out += check_text(rel, texts, accounts)
    return out


VM_OK = """resource "proxmox_virtual_environment_vm" "fixture" {
  node_name = "pve"
  %s
  lifecycle {
    prevent_destroy = true
  }
}
"""

TASK = "---\n- name: Fixture\n  hosts: all\n  tasks:\n    - name: Fixture task\n%s"

# name: (files written over a copy of the repository's checked tree, a substring of the expected finding)
FORBIDDEN = {
    "resource without prevent_destroy": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_vm" "x" {\n  node_name = "pve"\n}\n'},
                                         "prevent_destroy"),
    "prevent_destroy false": ({"terraform/zz.tf": VM_OK.replace("prevent_destroy = true", "prevent_destroy = false") % ""},
                              "prevent_destroy"),
    "firewall resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_firewall_rules" "x" {}\n'},
                          "proxmox_virtual_environment_firewall_rules"),
    "cluster firewall resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_cluster_firewall" "x" {}\n'},
                                  "proxmox_virtual_environment_cluster_firewall"),
    "network resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_network_linux_bridge" "x" {}\n'},
                         "proxmox_virtual_environment_network_linux_bridge"),
    "user resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_user" "x" {}\n'}, "proxmox_virtual_environment_user"),
    "token resource": ({"terraform/zz.tf": 'resource "proxmox_user_token" "x" {}\n'}, "proxmox_user_token"),
    "role resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_role" "x" {}\n'}, "proxmox_virtual_environment_role"),
    "ACL resource": ({"terraform/zz.tf": 'resource "proxmox_acl" "x" {}\n'}, "proxmox_acl"),
    "group resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_group" "x" {}\n'}, "proxmox_virtual_environment_group"),
    "pool resource": ({"terraform/zz.tf": 'resource "proxmox_virtual_environment_pool" "x" {}\n'}, "proxmox_virtual_environment_pool"),
    "provider ssh block": ({"terraform/zz.tf": 'provider "proxmox" {\n  alias = "x"\n  ssh {\n    agent = true\n  }\n}\n'}, "ssh"),
    "provider auth ticket": ({"terraform/zz.tf": 'provider "proxmox" {\n  alias       = "x"\n  auth_ticket = var.t\n}\n'}, "auth_ticket"),
    "root_ticket": ({"terraform/zz.tf": 'locals {\n  root_ticket = "x"\n}\n'}, "root_ticket"),
    "provider password": ({"terraform/zz.tf": 'provider "proxmox" {\n  alias    = "x"\n  username = "u"\n  password = "p"\n}\n'},
                          "username"),
    "NIC firewall": ({"terraform/zz.tf": VM_OK % "network_device {\n    bridge   = \"vmbr0\"\n    firewall = true\n  }"}, "firewall"),
    "LXC NIC firewall": ({"terraform/zz.tf": VM_OK.replace("proxmox_virtual_environment_vm", "proxmox_virtual_environment_container") %
                          "network_interface {\n    name     = \"eth0\"\n    firewall = false\n  }"}, "firewall"),
    "secret variable not sensitive": ({"terraform/zz.tf": 'variable "api_token" {\n  type = string\n}\n'}, "sensitive"),
    "sshd config": ({"roles/fx/tasks/main.yml": "---\n- name: Harden\n  ansible.builtin.lineinfile:\n"
                                                "    path: /etc/ssh/sshd_config\n    line: PermitRootLogin no\n"}, "sshd_config"),
    "sshd drop-in template": ({"roles/fx/templates/10-x.conf.j2": "# /etc/ssh/sshd_config.d/10-x.conf\nPasswordAuthentication no\n"},
                              "sshd_config"),
    "/root": ({"roles/fx/tasks/main.yml": "---\n- name: Key\n  ansible.builtin.copy:\n    src: k\n    dest: /root/.ssh/authorized_keys\n"
                                          "    mode: \"0600\"\n"}, "/root"),
    "root's home by name": ({"roles/fx/tasks/main.yml": "---\n- name: Key\n  ansible.builtin.shell: cat k >> ~root/.ssh/authorized_keys\n"},
                            "~root"),
    "root password": ({"roles/fx/tasks/main.yml": "---\n- name: Root\n  ansible.builtin.user:\n    name: root\n    password: x\n"},
                      "root account"),
    "root key": ({"roles/fx/tasks/main.yml": "---\n- name: Root key\n  ansible.posix.authorized_key:\n    user: root\n    key: k\n"},
                 "root account"),
    "chpasswd": ({"roles/fx/tasks/main.yml": "---\n- name: Root\n  ansible.builtin.shell: echo root:x | chpasswd\n"}, "root account"),
    "shadow": ({"roles/fx/tasks/main.yml": "---\n- name: Shadow\n  ansible.builtin.lineinfile:\n    path: /etc/shadow\n    line: x\n"},
               "/etc/shadow"),
    "pveum on root@pam": ({"playbooks/fx.yml": TASK % "      ansible.builtin.command: pveum user modify root@pam --enable 0\n"},
                          "root@pam"),
    "host firewall": ({"roles/fx/tasks/main.yml": "---\n- name: Firewall\n  ansible.builtin.template:\n    src: fw.j2\n"
                                                  "    dest: /etc/pve/firewall/cluster.fw\n    mode: \"0640\"\n"}, "/etc/pve/firewall"),
    "host network": ({"templates/fx/interfaces.j2": "# written to /etc/network/interfaces\nauto vmbr0\n"}, "/etc/network/interfaces"),
    "pvesh on the firewall": ({"roles/fx/tasks/main.yml": "---\n- name: Firewall\n  ansible.builtin.command: pvesh set /cluster/firewall/options --enable 0\n"},
                              "/cluster/firewall/options"),
    "pvesh argv": ({"roles/fx/tasks/main.yml": "---\n- name: Node\n  ansible.builtin.command:\n    argv: [pvesh, set, /nodes/pve/dns, --dns1, x]\n"},
                   "/nodes/pve/dns"),
    "pvesh ACL for another user": ({"roles/fx/tasks/main.yml": "---\n- name: ACL\n  ansible.builtin.command: >-\n"
                                                               "    pvesh set /access/acl --path / --users other@pve --roles Administrator\n"},
                                   "/access/acl"),
    "pvesh templated path": ({"roles/fx/tasks/main.yml": "---\n- name: Any\n  ansible.builtin.command: pvesh set {{ path }} --x 1\n"},
                             "{{ path }}"),
    "pvesh templated verb": ({"roles/fx/tasks/main.yml": "---\n- name: Any\n  ansible.builtin.command: pvesh {{ verb }} /nodes\n"},
                             "pvesh"),
    "workflow writes /root": ({".github/workflows/fx.yml": "---\non: push\njobs:\n  x:\n    runs-on: ubuntu-24.04\n    steps:\n"
                                                           "      - run: ssh host 'sudo tee /root/.ssh/authorized_keys' < k\n"}, "/root"),
}

# Shapes the host role needs, each of which must pass.
ALLOWED = {
    "storage and backup jobs": "pvesh create /storage --storage x --type dir\npvesh set /cluster/backup/pve-setup-guests --schedule 03:15",
    "terraform@pve objects": "pvesh create /access/users --userid terraform@pve\npvesh create /access/roles --roleid TerraformGuests --privs VM.Audit\n"
                             "pvesh set /access/acl --path /vms --roles TerraformGuests --tokens 'terraform@pve!homelab'\n"
                             "pvesh create /access/users/terraform@pve/token/homelab --privsep 1\npvesh delete /access/users/terraform@pve/token/homelab",
    "reads": "pvesh get /cluster/resources --type vm --output-format json\npvesh get /nodes/pve/storage",
    "pveum on terraform@pve": "pveum user token add terraform@pve homelab --privsep 1",
    "root-owned files elsewhere": "install -o root -g root -m 0700 -d /var/lib/homelab/terraform",
}


def copy_scope(dst):
    for part in SCOPE:
        src = ROOT / part
        if src.is_dir():
            shutil.copytree(src, dst / part)


def findings_with(files):
    with tempfile.TemporaryDirectory() as d:
        tree = Path(d)
        copy_scope(tree)
        for rel, text in files.items():
            Path(tree, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(tree, rel).write_text(text)
        return check(tree)


class RootAccessStatic(unittest.TestCase):
    def test_repository_passes(self):
        self.assertEqual(check(ROOT), [])

    def test_module_is_checked(self):
        self.assertTrue(list((ROOT / "terraform").glob("*.tf")), "no Terraform module to check")

    def test_each_forbidden_shape_fails(self):
        for name, (files, expect) in FORBIDDEN.items():
            with self.subTest(name):
                found = findings_with(files)
                self.assertTrue(any(expect in f for f in found), f"{name}: expected a finding naming {expect!r}, got {found}")

    def test_each_allowed_shape_passes(self):
        for name, script in ALLOWED.items():
            with self.subTest(name):
                task = "---\n- name: Allowed\n  ansible.builtin.shell: |\n" + "".join(f"    {ln}\n" for ln in script.splitlines())
                self.assertEqual(findings_with({"roles/fx/tasks/main.yml": task}), [])


if __name__ == "__main__":
    if len(sys.argv) == 2:
        found = check(Path(sys.argv[1]))
        print("\n".join(found) or "root-access static check: clean")
        sys.exit(1 if found else 0)
    unittest.main(verbosity=2)
