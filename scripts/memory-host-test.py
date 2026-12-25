#!/usr/bin/env python3
"""roles/memory_host: the Compose project and Honcho's environment rendered with the role's defaults by Ansible's
templar, the role's assert on the inventory's memory limits, the client side in roles/agent_host, the guest's firewall
table, and memory-key: its claims and signature, not Honcho's acceptance, which a converge proves (tasks/verify.yml)."""
import base64
import ipaddress
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROLE = Path(__file__).resolve().parent.parent / "roles/memory_host"
TODAY = {"memory-database": "384m", "memory-embed": "768m", "memory-api": "512m", "memory-deriver": "512m"}
SECRET = "s" * 40


def load(loader, path):
    return loader.load_from_file(str(ROLE / path), trusted_as_template=True)


def templar(setting=None):
    loader = DataLoader()
    variables = {**load(loader, "../../playbooks/group_vars/all/pins.yml"), **load(loader, "defaults/main.yml"),
                 "memory_llm_host": "llm", "memory_model": "m:1", "_memory_llm_ip": "100.64.0.9", "_memory_ip": "100.64.0.12",
                 "edge_secrets": {"memory_db_password": "d" * 40, "memory_jwt_secret": SECRET}}
    if setting is not None:
        variables["memory_container_memory_mib"] = setting
    return Templar(loader=loader, variables=variables)


def render(name, setting=None):
    # trim_blocks as the template module sets it.
    return templar(setting).template(trust_as_template((ROLE / "templates" / name).read_text()), overrides={"trim_blocks": True})


def services(setting=None):
    return {s["container_name"]: s for s in yaml.safe_load(render("compose.yaml.j2", setting))["services"].values()}


def refusals(setting):
    """The conditions on the setting, of the role's assert, that do not hold."""
    conditions = [c for t in load(DataLoader(), "tasks/main.yml") for c in t.get("ansible.builtin.assert", {}).get("that", [])
                  if "memory_container_memory_mib" in c]
    if not conditions:
        raise AssertionError("tasks/main.yml asserts nothing about memory_container_memory_mib")
    return [c for c in conditions if not templar(setting).evaluate_conditional(c)]


class Project(unittest.TestCase):
    def test_only_the_api_is_published_and_only_on_the_tailnet_address(self):
        published = {name: s["ports"] for name, s in services().items() if "ports" in s}
        self.assertEqual(published, {"memory-api": ["100.64.0.12:8000:8000"]})
        self.assertEqual({n for n, s in services().items() if s.get("network_mode") == "host"}, set())

    def test_the_limits_and_the_database_buffers_follow_the_inventory(self):
        self.assertEqual({n: s["mem_limit"] for n, s in services().items() if "mem_limit" in s}, TODAY)
        self.assertIn("shared_buffers=96MB", services()["memory-database"]["command"])
        for mib in (464, "464"):
            database = services({"memory-database": mib})["memory-database"]
            self.assertEqual(database["mem_limit"], "464m")
            self.assertIn("shared_buffers=116MB", database["command"])
        self.assertEqual(refusals(None), [])
        self.assertEqual(refusals({"memory-embed": 400}), [])

    def test_an_unknown_name_or_a_value_that_is_no_number_fails(self):
        for setting in ({"memory-embedd": 400}, {"hermes": 1024}, {"memory-embed": "400m"}, {"memory-embed": 0},
                        {"memory-api": None}):
            with self.subTest(setting=setting):
                self.assertNotEqual(refusals(setting), [])

    def test_every_model_call_goes_to_the_llm_guest_or_the_embedding_container(self):
        env = dict(line.split("=", 1) for line in render("honcho.env.j2").splitlines() if line and not line.startswith("#"))
        bases = {k: v for k, v in env.items() if k.endswith("BASE_URL")}
        self.assertEqual(set(bases.values()), {"http://llm:11434/v1", "http://embed:11434/v1"})
        self.assertEqual([k for k, v in bases.items() if "embed" in v], ["EMBEDDING_MODEL_CONFIG__OVERRIDES__BASE_URL"])
        # Every feature that names a model names where it is called: Honcho's default is a cloud provider.
        models = {k.rsplit("__MODEL", 1)[0] for k in env if k.endswith("MODEL_CONFIG__MODEL")}
        self.assertEqual(models, {k.rsplit("__OVERRIDES__BASE_URL", 1)[0] for k in bases})
        self.assertEqual((env["AUTH_USE_AUTH"], env["SENTRY_ENABLED"]), ("true", "false"))
        self.assertEqual(env["EMBEDDING_MODEL_CONFIG__MODEL"], "nomic-embed-text:v1.5")
        self.assertEqual(services()["memory-deriver"]["extra_hosts"], ["llm:100.64.0.9"])


class Client(unittest.TestCase):
    """roles/agent_host: Hermes calls the memory guest by the name its container resolves, and keeps what it once ran."""

    def agent(self):
        role, loader = ROLE.parent / "agent_host", DataLoader()
        variables = {**load(loader, "../../playbooks/group_vars/all/pins.yml"), **load(loader, "../agent_host/defaults/main.yml"),
                     **load(loader, "../agent_host/vars/main.yml"), "agent_memory": "honcho", "agent_memory_host": "honcho",
                     "agent_memory_people": [{"name": "ada", "discord": "1" * 18}], "agent_llm_host": "llm",
                     "_agent_llm_ip": "100.64.0.9", "_agent_memory_ip": "100.64.0.12"}
        return role, Templar(loader=loader, variables=variables)

    def test_the_plugin_is_pointed_at_the_memory_guest_and_the_container_can_resolve_it(self):
        role, templar_ = self.agent()
        plugin = templar_.template(trust_as_template("{{ agent_host_memory_plugin }}"))
        self.assertEqual((plugin["baseUrl"], plugin["workspace"]), ("http://honcho:8000", "household"))
        # The plugin drops an environment's key for an address in private or tailnet space (its client.py).
        with self.assertRaises(ValueError):
            ipaddress.ip_address(plugin["baseUrl"].split("//")[1].split(":")[0])
        text = templar_.template(trust_as_template((role / "templates/compose.yaml.j2").read_text()), overrides={"trim_blocks": True})
        hermes = yaml.safe_load(text)["services"]["hermes"]
        self.assertEqual(hermes["extra_hosts"], ["llm:100.64.0.9", "honcho:100.64.0.12"])
        self.assertNotIn("networks", hermes)

    def test_the_key_is_proven_before_the_vms_own_project_is_stopped(self):
        names = [t["name"] for t in yaml.safe_load((ROLE.parent / "agent_host/tasks/memory.yml").read_text())]
        self.assertLess(names.index("The memory guest answers Hermes's key for its workspace"),
                        names.index("The VM's own memory project is stopped and starts no more"))

    def test_retiring_the_vms_own_project_runs_no_docker_command_and_removes_only_its_units(self):
        tasks = yaml.safe_load((ROLE.parent / "agent_host/tasks/memory.yml").read_text())
        # Stopping the unit takes the containers down and keeps the named volume; nothing else here runs Docker.
        self.assertEqual([t["name"] for t in tasks if {"ansible.builtin.shell", "ansible.builtin.raw"} & set(t)
                          or "docker" in str(t.get("ansible.builtin.command", ""))], [])
        absent = [t for t in tasks if t.get("ansible.builtin.file", {}).get("state") == "absent"]
        self.assertEqual([t["ansible.builtin.file"]["path"] for t in absent], ["/etc/systemd/system/{{ item }}"])
        self.assertEqual([t["loop"] for t in absent], [["memory-dump.timer", "memory-dump.service", "memory.service"]])


class Firewall(unittest.TestCase):
    """roles/contained_guest: a published port is forwarded, not input: the table drops what the LAN starts towards a container."""

    def test_nothing_new_from_the_lan_interface_is_forwarded(self):
        text = Templar(loader=DataLoader(), variables={
            "contained_guest_lan_interface": "ens18", "contained_guest_peers": ["192.0.2.51"], "contained_guest_nonpublic": ["10.0.0.0/8"],
            "contained_guest_lan": {"dhcp": "192.0.2.1", "dns": "192.0.2.1"}}).template(
                trust_as_template((ROLE.parent / "contained_guest/templates/egress.nft.j2").read_text()), overrides={"trim_blocks": True})
        forward = text[text.index("chain forward {"):text.index("chain input {")].splitlines()
        rules = [x.strip() for x in forward if x.strip() and not x.strip().startswith(("chain", "type", "}"))]
        self.assertEqual(rules, ['iifname "ens18" ct state new drop', "jump egress"])


class Key(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="memory-key-"))
        (self.dir / "honcho.env").write_text(f"LOG_LEVEL=INFO\nAUTH_JWT_SECRET={SECRET}\n")
        (self.dir / "workspaces").write_text("household\ncareer\n")

    def key(self, *argv):
        return subprocess.run([sys.executable, str(ROLE / "files/memory-key"), *argv], capture_output=True, text=True,
                              check=False, env={**os.environ, "MEMORY_KEY_DIR": str(self.dir)})

    def test_a_key_is_signed_with_the_secret_and_names_one_workspace(self):
        r = self.key("career")
        self.assertEqual(r.returncode, 0, r.stderr)
        head, body, sig = r.stdout.strip().split(".")
        want = base64.urlsafe_b64encode(hmac.new(SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()).rstrip(b"=")
        self.assertEqual(sig, want.decode())
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        self.assertEqual({k: v for k, v in claims.items() if k != "t"}, {"w": "career"})
        self.assertEqual(json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))), {"alg": "HS256", "typ": "JWT"})

    def test_a_workspace_the_inventory_does_not_list_gets_no_key_and_the_secret_is_never_printed(self):
        for argv in (["other"], [], ["household", "career"], [""]):
            with self.subTest(argv=argv):
                r = self.key(*argv)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.stdout, "")
                self.assertNotIn(SECRET, r.stderr)
        self.assertNotIn(SECRET, self.key("household").stdout)


if __name__ == "__main__":
    unittest.main()
