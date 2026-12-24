#!/usr/bin/env python3
"""roles/agent_host: the inventory's agent_container_memory_mib over the Compose templates of Hermes's memory and tool
servers, rendered with the role's defaults by Ansible's templar, and the role's assert on it."""
import unittest
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROLE = Path(__file__).resolve().parent.parent / "roles/agent_host"
TOOLS = [{"name": name, "repo": f"https://github.com/o/{name}", "commit": "0" * 40, "port": 8000, "tools_include": ["a"]}
         for name in ("weather", "news")]
TODAY = {"memory-database": "384m", "memory-embed": "768m", "memory-api": "512m", "memory-deriver": "512m",
         "tool-weather": "256m", "tool-news": "256m"}


def load(loader, path):
    return loader.load_from_file(str(ROLE / path), trusted_as_template=True)


def templar(setting):
    loader = DataLoader()
    # The pins the image names come from, and what tasks/main.yml passes: none of it is about memory.
    variables = {**load(loader, "../../playbooks/group_vars/all/pins.yml"), **load(loader, "defaults/main.yml"),
                 "agent_llm_host": "llm", "_agent_llm_ip": "192.0.2.1", "agent_tool_servers": TOOLS}
    if setting is not None:
        variables["agent_container_memory_mib"] = setting
    return Templar(loader=loader, variables=variables)


def services(setting=None):
    """Every service of both projects, by container name."""
    out = {}
    for project in ("memory", "tools"):
        source = trust_as_template((ROLE / f"templates/{project}-compose.yaml.j2").read_text())
        # trim_blocks as the template module sets it.
        text = templar(setting).template(source, overrides={"trim_blocks": True})
        out.update({s["container_name"]: s for s in yaml.safe_load(text)["services"].values()})
    return out


def limits(setting=None):
    return {name: s["mem_limit"] for name, s in services(setting).items() if "mem_limit" in s}


def refusals(setting):
    """The conditions on the setting, of the role's assert, that do not hold."""
    tasks = load(DataLoader(), "tasks/main.yml")
    conditions = [c for t in tasks for c in t.get("ansible.builtin.assert", {}).get("that", [])
                  if "agent_container_memory_mib" in c]
    if not conditions:
        raise AssertionError("tasks/main.yml asserts nothing about agent_container_memory_mib")
    return [c for c in conditions if not templar(setting).evaluate_conditional(c)]


class ContainerMemory(unittest.TestCase):
    def test_without_the_setting_nothing_changes(self):
        self.assertEqual(limits(), TODAY)
        self.assertIn("shared_buffers=96MB", services()["memory-database"]["command"])
        self.assertEqual(refusals(None), [])

    def test_a_named_container_takes_its_limit(self):
        setting = {"memory-embed": 400, "tool-weather": 128}
        self.assertEqual(limits(setting), {**TODAY, "memory-embed": "400m", "tool-weather": "128m"})
        self.assertEqual(refusals(setting), [])

    def test_shared_buffers_is_a_quarter_of_the_database(self):
        for mib in (464, "464"):
            database = services({"memory-database": mib})["memory-database"]
            self.assertEqual(database["mem_limit"], "464m")
            self.assertIn("shared_buffers=116MB", database["command"])

    def test_an_unknown_name_or_a_value_that_is_no_number_fails(self):
        for setting in ({"memory-embedd": 400}, {"hermes": 1024}, {"tool-other": 128}, {"memory-embed": "400m"},
                        {"memory-embed": 0}, {"tool-weather": None}):
            with self.subTest(setting=setting):
                self.assertNotEqual(refusals(setting), [])

    def test_the_assert_runs_before_anything_is_written(self):
        tasks = load(DataLoader(), "tasks/main.yml")
        at = next(i for i, t in enumerate(tasks)
                  if any("agent_container_memory_mib" in c for c in t.get("ansible.builtin.assert", {}).get("that", [])))
        self.assertEqual([t["name"] for t in tasks[:at] if "ansible.builtin.assert" not in t], [])


if __name__ == "__main__":
    unittest.main()
