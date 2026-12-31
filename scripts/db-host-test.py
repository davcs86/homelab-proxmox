#!/usr/bin/env python3
"""roles/db_host: the extensions SQL and the roles' connection limits rendered with the role's defaults by Ansible's
templar, which databases TimescaleDB's update and check reach, and the held packages against the guest role's pins."""
import sys
import unittest
from pathlib import Path

from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles/db_host"
PLATFORM = ROOT.parent / "platform"
PINS = ROOT / "playbooks/group_vars/all/pins.yml"
EXAMPLE = ROOT / "examples/instance-home/inventory/group_vars/all/main.yml"
TIMESCALEDB = {"database": "plain"}
VECTOR = {"database": "vectors", "extensions": ["vector", "pg_trgm"]}
BOTH = {"database": "both", "extensions": ["timescaledb", "vector"]}


def templar(**extra):
    loader = DataLoader()
    variables = {}
    for path in (PLATFORM / "versions.yml", PINS, EXAMPLE, ROLE / "defaults/main.yml", ROOT / "roles/guest/vars/main.yml"):
        variables.update(loader.load_from_file(str(path), trusted_as_template=True))
    return Templar(loader=loader, variables={**variables, **extra})


def task(file, key, value):
    tasks = DataLoader().load_from_file(str(ROLE / "tasks" / file), trusted_as_template=True)
    found = [t for t in tasks if value in str(t.get(key, ""))]
    assert len(found) == 1, f"{file}: {len(found)} tasks with {value!r} in {key}"
    return found[0]


def extensions_task():
    return task("workloads.yml", "name", "Extension and schema privileges")


def sql(item):
    text = (ROLE / "templates/extensions.sql.j2").read_text()
    return templar(item=item).template(trust_as_template(text), overrides={"trim_blocks": True}).strip().splitlines()


def loop(t):
    return [w["database"] for w in templar(db_workloads=[TIMESCALEDB, VECTOR, BOTH]).template(t["loop"])]


class Extensions(unittest.TestCase):
    def test_a_workload_without_the_key_gets_timescaledb(self):
        self.assertIn("'extensions.sql.j2'", extensions_task()["args"]["stdin"])
        self.assertEqual(sql(TIMESCALEDB), ["CREATE EXTENSION IF NOT EXISTS timescaledb;",
                                            "REVOKE CREATE ON SCHEMA public FROM PUBLIC;"])

    def test_a_workload_gets_only_the_extensions_it_names(self):
        self.assertEqual(sql(VECTOR), ["CREATE EXTENSION IF NOT EXISTS vector;", "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
                                       "REVOKE CREATE ON SCHEMA public FROM PUBLIC;"])

    def test_one_extension_that_was_missing_counts_as_changed(self):
        exists = 'NOTICE:  extension "{}" already exists, skipping\n'
        for stderr, changed in (("", True), (exists.format("vector"), True),
                                (exists.format("vector") + exists.format("pg_trgm"), False)):
            with self.subTest(stderr=stderr):
                t = templar(item=VECTOR, _ext_sql={"stderr": stderr})
                self.assertEqual(t.evaluate_conditional(extensions_task()["changed_when"]), changed)

    def test_timescaledb_is_updated_after_the_extensions_alone_in_its_session(self):
        update = task("workloads.yml", "ansible.builtin.command", "ALTER EXTENSION")
        tasks = DataLoader().load_from_file(str(ROLE / "tasks/workloads.yml"), trusted_as_template=True)
        names = [t["name"] for t in tasks]
        self.assertGreater(names.index(update["name"]), names.index(extensions_task()["name"]))
        self.assertEqual(loop(update), ["plain", "both"])
        t = templar(item=TIMESCALEDB, db_timescaledb_version="9.9.9")
        self.assertEqual(t.template(update["ansible.builtin.command"]),
                         "psql -X -d plain -c \"ALTER EXTENSION timescaledb UPDATE TO '9.9.9'\"")
        for stderr, changed in (("", True), ('NOTICE:  version "9.9.9" of extension "timescaledb" is already installed', False)):
            with self.subTest(stderr=stderr):
                self.assertEqual(templar(_ts_update={"stderr": stderr}).evaluate_conditional(update["changed_when"]), changed)

    def test_timescaledb_is_checked_only_where_it_is_wanted(self):
        self.assertEqual(loop(task("verify.yml", "name", "TimescaleDB version in each database")), ["plain", "both"])


class Start(unittest.TestCase):
    def test_a_service_that_waits_for_the_tailnet_address_tries_again(self):
        """After a power cut the address came later than the wait lasts, and the database stayed down. A server stopped on
        purpose without systemctl leaves a failed unit too, and must not come back."""
        drop_in = task("postgres.yml", "name", "Start order for services that bind to the tailnet address")
        self.assertEqual(templar(db_pg_service="postgresql@18-main", pgbackrest_repo_enabled=True).template(drop_in["loop"]),
                         ["postgresql@18-main", "pgbouncer", "pgbackrest-server"])
        service = drop_in["ansible.builtin.copy"]["content"].split("[Service]\n")[1].splitlines()
        self.assertTrue(service[0].startswith("ExecStartPre=/usr/local/sbin/wait-tailnet-ip "))
        self.assertIn("Restart=on-failure", service)
        self.assertIn("RestartPreventExitStatus=0", service)


class Limits(unittest.TestCase):
    def test_the_limits_must_fit(self):
        condition = task("postgres.yml", "name", "connection limit")["ansible.builtin.assert"]["that"]
        workloads = [{"connection_limit": n} for n in (40, 40, 22)]
        for connections, fits in ((90, False), (112, True)):
            with self.subTest(max_connections=connections):
                t = templar(db_workloads=workloads, db_pg_settings={"max_connections": connections})
                self.assertEqual(t.evaluate_conditional(condition), fits)


class Packages(unittest.TestCase):
    def test_every_held_package_is_a_pin_of_the_guest_role(self):
        t = templar()
        held = t.template(task("packages.yml", "name", "Hold the pinned packages")["loop"])
        pins = t.template(t.available_variables["guest_pins"])
        installed = dict(p.split("=") for p in t.template(task("packages.yml", "name", "Pinned PostgreSQL")["ansible.builtin.apt"]["name"]))
        self.assertEqual({p: pins.get(p) for p in held}, installed)
        self.assertIn(f"postgresql-{t.available_variables['db_postgres_major']}-pgvector", held)

    def test_a_held_package_can_move_to_its_new_pin(self):
        self.assertIs(task("packages.yml", "name", "Pinned PostgreSQL")["ansible.builtin.apt"].get("allow_change_held_packages"), True)

    def test_a_check_before_the_converge_holds_nothing_not_yet_installed(self):
        install = task("packages.yml", "name", "Pinned PostgreSQL")
        when = task("packages.yml", "name", "Hold the pinned packages").get("when", "true")
        for check, changed, runs in ((True, True, False), (True, False, True), (False, True, True)):
            with self.subTest(check=check, changed=changed):
                t = templar(ansible_check_mode=check, **{install.get("register", "_none"): {"changed": changed}})
                self.assertEqual(t.evaluate_conditional(trust_as_template(when)), runs)


if __name__ == "__main__":
    sys.exit(unittest.main())
