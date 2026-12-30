#!/usr/bin/env python3
"""roles/memory_host: the Compose project and Honcho's environment rendered with the role's defaults by Ansible's
templar, with its own database and with an external one, the role's asserts on the inventory's memory limits and database host,
memory-dump, the guest's firewall table, and memory-key: its claims and signature, not Honcho's acceptance, which a converge proves (tasks/verify.yml)."""
import base64
import hashlib
import hmac
import json
import os
import re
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
EXTERNAL = {"memory_db_host": "db", "_memory_db_ip": "100.64.0.13"}


def load(loader, path):
    return loader.load_from_file(str(ROLE / path), trusted_as_template=True)


def templar(setting=None, **extra):
    loader = DataLoader()
    variables = {**load(loader, "../../playbooks/group_vars/all/pins.yml"), **load(loader, "defaults/main.yml"),
                 "memory_llm_host": "llm", "memory_model": "m:1", "_memory_llm_ip": "100.64.0.9", "_memory_ip": "100.64.0.12",
                 "edge_secrets": {"memory_db_password": "d" * 40, "memory_jwt_secret": SECRET}, **extra}
    if setting is not None:
        variables["memory_container_memory_mib"] = setting
    return Templar(loader=loader, variables=variables)


def render(name, setting=None, **extra):
    # trim_blocks as the template module sets it.
    return templar(setting, **extra).template(trust_as_template((ROLE / "templates" / name).read_text()), overrides={"trim_blocks": True})


def services(setting=None, **extra):
    return {s["container_name"]: s for s in yaml.safe_load(render("compose.yaml.j2", setting, **extra))["services"].values()}


def refusals(setting, key="memory_container_memory_mib", **extra):
    """The conditions on the inventory's key, of the role's asserts, that do not hold."""
    conditions = [c for t in load(DataLoader(), "tasks/main.yml") for c in t.get("ansible.builtin.assert", {}).get("that", [])
                  if key in c]
    if not conditions:
        raise AssertionError(f"tasks/main.yml asserts nothing about {key}")
    return [c for c in conditions if not templar(setting, **extra).evaluate_conditional(c)]


def task(name):
    (found,) = [t for t in load(DataLoader(), "tasks/main.yml") if t["name"] == name]
    return found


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


class Start(unittest.TestCase):
    def test_the_project_waits_for_the_address_and_replaces_what_docker_started(self):
        """After a power cut Docker started the API before the address was there; Compose then kept it, without a network."""
        for extra in ({}, EXTERNAL):
            unit = render("memory.service.j2", **extra)
            self.assertIn("tailscale ip -4", re.search(r"^ExecStartPre=(.*)$", unit, re.M)[1])
            self.assertRegex(unit, r"(?m)^ExecStart=/usr/bin/docker compose .* up -d .*--force-recreate$")
            self.assertRegex(unit, r"(?m)^Restart=on-failure$")


class ExternalDatabase(unittest.TestCase):
    """memory_db_host: the PostgreSQL of a host of group database, in place of the project's own."""

    def test_an_external_database_replaces_the_container(self):
        project = yaml.safe_load(render("compose.yaml.j2", **EXTERNAL))
        self.assertEqual(set(project["services"]), {"client", "embed", "init", "api", "deriver"})
        self.assertEqual(set(project["volumes"]), {"embed"})
        self.assertNotIn("depends_on", project["services"]["init"])
        for name in ("client", "init", "api", "deriver"):
            self.assertIn("db:100.64.0.13", project["services"][name]["extra_hosts"], name)
        self.assertEqual({n: s["ports"] for n, s in project["services"].items() if "ports" in s}, {"api": ["100.64.0.12:8000:8000"]})
        client = project["services"]["client"]
        self.assertEqual((client["container_name"], client["command"], client["mem_limit"]), ("memory-client", ["sleep", "infinity"], "64m"))
        self.assertEqual(client["env_file"], ["/etc/homelab/memory/client.env"])
        # The image declares a volume there: Docker makes a new one for each new container unless something is mounted on it.
        self.assertEqual((client["tmpfs"], client.get("volumes")), (["/var/lib/postgresql"], None))

    def test_the_address_asks_for_tls(self):
        (uri,) = [x for x in render("honcho.env.j2", **EXTERNAL).splitlines() if x.startswith("DB_CONNECTION_URI=")]
        self.assertEqual(uri, f"DB_CONNECTION_URI=postgresql+psycopg://honcho:{'d' * 40}@db:5432/honcho?sslmode=require")

    def test_the_host_is_one_of_group_database(self):
        groups = {"database": ["db"], "llms": ["llm"]}
        self.assertEqual(refusals(None, "memory_db_host", groups=groups), [])
        self.assertEqual(refusals(None, "memory_db_host", groups=groups, **EXTERNAL), [])
        for host in ("llm", "", None):
            with self.subTest(host=host):
                self.assertNotEqual(refusals(None, "memory_db_host", groups=groups, memory_db_host=host), [])

    def test_a_limit_for_the_missing_container_fails(self):
        self.assertNotEqual(refusals({"memory-database": 384}, **EXTERNAL), [])
        self.assertNotEqual(refusals({"memory-client": 96}), [])
        self.assertEqual(refusals({"memory-client": 96}, **EXTERNAL), [])
        self.assertEqual(services({"memory-client": 96}, **EXTERNAL)["memory-client"]["mem_limit"], "96m")

    def test_each_mode_writes_its_own_environment_for_root_alone_and_removes_the_other(self):
        written = {t["ansible.builtin.copy"]["dest"].rpartition("/")[2]: t for t in load(DataLoader(), "tasks/main.yml")
                   if t.get("ansible.builtin.copy", {}).get("dest", "").endswith(("/database.env", "/client.env"))}
        want = {"database.env": {"POSTGRES_PASSWORD": "d" * 40, "PGDATA": "/var/lib/postgresql/data/pgdata"},
                "client.env": {"PGHOST": "db", "PGPORT": "5432", "PGUSER": "honcho", "PGDATABASE": "honcho", "PGPASSWORD": "d" * 40,
                               "PGSSLMODE": "require"}}
        self.assertEqual(set(written), set(want))
        remove = task("The environment of the database this project no longer uses is removed")["ansible.builtin.file"]
        self.assertEqual(remove["state"], "absent")
        for extra, mine, other in (({}, "database.env", "client.env"), (EXTERNAL, "client.env", "database.env")):
            with self.subTest(mine=mine):
                t = templar(**extra)
                self.assertEqual([n for n, x in written.items() if t.evaluate_conditional(x["when"])], [mine])
                copy = written[mine]["ansible.builtin.copy"]
                self.assertEqual(dict(line.split("=", 1) for line in t.template(copy["content"]).splitlines()), want[mine])
                self.assertEqual((copy["owner"], copy["mode"], written[mine]["no_log"]), ("root", "0600", True))
                self.assertEqual(t.template(remove["path"]), f"/etc/homelab/memory/{other}")

    def test_the_images_held_are_the_ones_the_project_runs(self):
        for extra, database in (({}, "pgvector/pgvector:pg15@sha256:"), (EXTERNAL, "postgres:18-alpine@sha256:")):
            with self.subTest(database=database):
                held = templar(**extra).template(task("Images the VM holds")["loop"])
                self.assertEqual(set(held), {s["image"] for s in services(**extra).values()})
                self.assertEqual(len([i for i in held if i.startswith(database)]), 1)

    def test_the_dump_and_the_probe_ask_the_database_in_use(self):
        for extra, container, user in (({}, "memory-database", "postgres"), (EXTERNAL, "memory-client", "honcho")):
            with self.subTest(container=container):
                probe = task("Egress table, LAN checks and the probe")["vars"]["contained_guest_probe"]["memory"]["db"]
                self.assertEqual(templar(**extra).template(probe), {"container": container, "user": user})
                tmp = Path(tempfile.mkdtemp(prefix="memory-dump-"))
                (tmp / "docker").write_text('#!/bin/sh\necho "$*"\n')
                (tmp / "docker").chmod(0o755)
                argv = re.search(r"^ExecStart=/usr/local/sbin/memory-dump /var/lib/homelab/memory-dumps (.+)$",
                                 render("memory-dump.service.j2", **extra), re.M)[1].split()
                r = subprocess.run([str(ROLE / "files/memory-dump"), str(tmp), *argv], capture_output=True, text=True, check=False,
                                   env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"})
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                (dump,) = tmp.glob("honcho-*.dump")
                self.assertEqual(dump.read_text(), f"exec {container} pg_dump -U {user} -Fc {user}\n")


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

    SITE = {"lan": {"dns": "192.0.2.1"}, "guests": [
        {"name": "agent", "contained": True, "lan_address": "192.0.2.51", "lan_peers": ["web", "db", "off"]},
        {"name": "llm", "contained": True, "lan_address": "192.0.2.60"},
        {"name": "gone", "contained": True, "lan_address": "192.0.2.61", "state": "down"},
        {"name": "db", "lan_address": "192.0.2.52"},
        {"name": "web", "lan_address": "192.0.2.53", "state": "up"},
        {"name": "off", "lan_address": "192.0.2.54", "state": "down"},
        {"name": "other", "lan_address": "192.0.2.55"}]}

    def host_firewall(self, site, name):
        path = Path(tempfile.mkdtemp(prefix="peers-")) / "site.json"
        path.write_text(json.dumps(site))
        return subprocess.run([sys.executable, str(ROLE.parent.parent / "scripts/guest-firewall.py"), str(path), name],
                              capture_output=True, text=True, check=False)

    def test_the_hosts_file_and_the_guests_table_give_the_same_peers(self):
        loader = DataLoader()
        for name, want in (("agent", ["192.0.2.52", "192.0.2.53", "192.0.2.60"]), ("llm", ["192.0.2.51"])):
            with self.subTest(name=name):
                variables = {**load(loader, "../contained_guest/vars/main.yml"), "contained_guest_site": self.SITE,
                             "inventory_hostname": name}
                role = Templar(loader=loader, variables=variables).template(variables["contained_guest_peers"])
                self.assertEqual(role, want)
                r = self.host_firewall(self.SITE, name)
                self.assertEqual(r.returncode, 0, r.stderr)
                for rule in (r"^OUT ACCEPT -source \S+ -dest (\S+) -p udp -dport 41641$",
                             r"^IN ACCEPT -source (\S+) -dest \S+ -p udp -dport 41641$"):
                    self.assertEqual(re.findall(rule, r.stdout, re.M), want)

    def test_a_wrong_lan_peer_gets_no_firewall_file(self):
        def edited(guest, **change):
            site = json.loads(json.dumps(self.SITE))
            next(g for g in site["guests"] if g["name"] == guest).update(change)
            return site

        for label, site in (("no such guest", edited("agent", lan_peers=["nobody"])),
                            ("contained", edited("agent", lan_peers=["llm"])),
                            ("itself", edited("agent", lan_peers=["agent"])),
                            ("no address", edited("db", lan_address=None)),
                            ("not a list", edited("agent", lan_peers="db")),
                            ("null", edited("agent", lan_peers=None))):
            with self.subTest(label=label):
                r = self.host_firewall(site, "agent")
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)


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
