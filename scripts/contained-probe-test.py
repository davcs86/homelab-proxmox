#!/usr/bin/env python3
"""roles/contained_guest/files/homelab-probe: which checks a configuration turns on, the order of the causes, the one
line it writes. Commands and HTTP reads are replaced; nothing here touches the machine."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

PROBE = Path(__file__).resolve().parent.parent / "roles/contained_guest/files/homelab-probe"
LLM = {"lan_interface": "eth0", "lan_address": "192.0.2.50", "ollama": "http://100.64.0.9:11434",
       "gtt": {"glob": "", "budget_bytes": 1000}}


def load():
    loader = importlib.machinery.SourceFileLoader("homelab_probe", str(PROBE))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("homelab_probe", loader))
    loader.exec_module(module)
    return module


class Probe(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="probe-"))
        self.p = load()
        self.http = {"/api/version": {"version": "0"}, "/api/ps": {"models": [{"size": 5, "size_vram": 5}]}}
        self.cmd = {"ip": (0, json.dumps([{"addr_info": [{"local": "192.0.2.50"}]}])), "nft": (0, ""), "docker inspect": (0, "running healthy\n"),
                    "docker exec": (0, ""), "sha256sum": (0, "abc  /etc/hermes-managed/config.yaml\n"), "guard": (0, "ok\n")}
        self.calls = []
        self.p.get = lambda url, timeout=10: self.http.get("/" + url.split("/", 3)[3])

        def run(argv, timeout=30):
            self.calls.append(argv)
            key = " ".join(argv[:2]) if argv[0] == "docker" else argv[0]
            named = [k for k in self.cmd if argv[0] == "docker" and k.startswith(key + " ") and k.split()[2] in argv]
            return self.cmd[named[0] if named else key]
        self.p.run = run
        (self.tmp / "gtt").write_text("900\n")
        self.llm = json.loads(json.dumps(LLM))
        self.llm["gtt"]["glob"] = str(self.tmp / "gtt*")
        self.jobs = self.tmp / "jobs.json"
        self.agent = {"lan_interface": "eth0", "lan_address": "192.0.2.50", "ollama": LLM["ollama"], "hermes": {
            "container": "hermes", "config_guard": ["guard", "config.yaml", "store"], "mcp_servers": ["staging"], "jobs": str(self.jobs), "job_providers": ["custom"],
            "job_models": ["m:1"], "job_base_urls": ["http://llm:11434/v1"], "rendered": {"/etc/hermes-managed/config.yaml": "abc"}}}

    def memory(self):
        """A memory guest: every container of Honcho runs, the queue is empty, a dump is fresh."""
        (self.tmp / "honcho-1.dump").write_text("x")
        self.cmd.update({"docker inspect memory-database": (0, "running\n"), "docker inspect memory-api": (0, "running\n"),
                         "docker inspect memory-deriver": (0, "running\n"), "docker exec memory-database": (0, "0\n"),
                         "docker exec memory-api": (0, "")})
        return {"lan_interface": "eth0", "lan_address": "192.0.2.50", "llm_api": LLM["ollama"],
                "memory": {"queue_minutes": 30, "dumps": str(self.tmp), "dump_hours": 26}}

    def test_each_cause_of_the_memory_and_none_without_it(self):
        cases = {"honcho-db": lambda: self.cmd.update({"docker inspect memory-database": (0, "exited\n")}),
                 "honcho-api": lambda: self.cmd.update({"docker exec memory-api": (1, "")}),
                 "honcho-deriver": lambda: self.cmd.update({"docker inspect memory-deriver": (1, "")}),
                 "honcho-queue": lambda: self.cmd.update({"docker exec memory-database": (0, "3\n")}),
                 "memory-dump-stale": lambda: os.utime(self.tmp / "honcho-1.dump", (1, 1))}
        self.assertEqual(self.p.verdict(self.memory()), "ok")
        # A memory guest reports an LLM guest that does not answer, and not how that guest holds its models.
        self.http["/api/ps"] = {"models": [{"size": 5, "size_vram": 4}]}
        self.assertEqual(self.p.verdict(self.memory()), "ok")
        del self.http["/api/version"]
        self.assertEqual(self.p.verdict(self.memory()), "ollama")
        for cause, breakit in cases.items():
            with self.subTest(cause=cause):
                self.setUp()
                config = self.memory()
                breakit()
                self.assertEqual(self.p.verdict(config), cause)
        self.setUp()
        self.p.verdict(self.agent)
        self.assertFalse([c for c in self.calls if any(str(a).startswith("memory-") for a in c)])

    def test_an_external_database_is_asked_through_its_client(self):
        def external():
            config = self.memory()
            self.cmd = {k.replace("memory-database", "memory-client"): v for k, v in self.cmd.items()}
            return dict(config, memory=dict(config["memory"], db={"container": "memory-client", "user": "honcho"}))
        for config, container, user in ((external, "memory-client", "honcho"), (self.memory, "memory-database", "postgres")):
            with self.subTest(container=container):
                self.setUp()
                self.assertEqual(self.p.verdict(config()), "ok")
                asked = [c for c in self.calls if c[:2] == ["docker", "exec"] and c[2] != "memory-api"]
                self.assertEqual([c[2:6] for c in asked], [[container, "pg_isready", "-U", user], [container, "psql", "-U", user]])
        for cause, broken in (("honcho-db", {"docker inspect memory-client": (0, "exited\n")}),
                              ("honcho-db", {"docker exec memory-client": (2, "")}),
                              ("honcho-queue", {"docker exec memory-client": (0, "3\n")})):
            with self.subTest(cause=cause, broken=broken):
                self.setUp()
                config = external()
                self.cmd.update(broken)
                self.assertEqual(self.p.verdict(config), cause)

    def test_an_agent_reports_a_memory_guest_that_does_not_answer(self):
        agent = dict(self.agent, memory_api="http://100.64.0.12:8000")
        self.http["/health"] = {"status": "ok"}
        self.assertEqual(self.p.verdict(agent), "ok")
        del self.http["/health"]
        self.assertEqual(self.p.verdict(agent), "memory-unreachable")
        self.assertEqual(self.p.verdict(self.agent), "ok")

    def test_everything_fine_is_ok(self):
        self.assertEqual((self.p.verdict(self.llm), self.p.verdict(self.agent)), ("ok", "ok"))

    def test_each_cause_of_an_llm_guest(self):
        cases = {"ollama": lambda: self.http.pop("/api/version"),
                 "ollama-cpu-spill": lambda: self.http.update({"/api/ps": {"models": [{"size": 5, "size_vram": 4}]}}),
                 "gtt-over-budget": lambda: (self.tmp / "gtt").write_text("1001\n"),
                 "lan-drift": lambda: self.cmd.update(ip=(0, json.dumps([{"addr_info": [{"local": "192.0.2.51"}]}]))),
                 "egress-table": lambda: self.cmd.update(nft=(1, ""))}
        for cause, breakit in cases.items():
            with self.subTest(cause=cause):
                self.setUp()
                breakit()
                self.assertEqual(self.p.verdict(self.llm), cause)

    def test_no_loaded_model_and_a_second_gpu_file_pass_or_add_up(self):
        self.http["/api/ps"] = {"models": []}
        self.assertEqual(self.p.verdict(self.llm), "ok")
        (self.tmp / "gtt2").write_text("200\n")
        self.assertEqual(self.p.verdict(self.llm), "gtt-over-budget")

    def test_each_cause_of_an_agent(self):
        cases = {"hermes": lambda: self.cmd.update({"docker inspect": (0, "running unhealthy\n")}),
                 "hermes-config": lambda: self.cmd.update(guard=(1, "")),
                 "mcp-auth-staging": lambda: self.cmd.update({"docker exec": (1, "")}),
                 "job-cloud-pin": lambda: self.jobs.write_text(json.dumps({"jobs": [{"id": "a", "provider": "openrouter"}]})),
                 "mcp-tools-drift": lambda: self.cmd.update(sha256sum=(0, "def  x\n"))}
        for cause, breakit in cases.items():
            with self.subTest(cause=cause):
                self.setUp()
                breakit()
                self.assertEqual(self.p.verdict(self.agent), cause)
        self.assertIn(["docker", "exec", "hermes", "hermes", "mcp", "test", "staging"], self.calls)
        self.assertIn(["guard", "config.yaml", "store"], self.calls)

    def test_a_job_may_name_only_the_local_provider_model_and_endpoint(self):
        ok = [{"id": "a"}, {"id": "b", "provider": "custom", "model": "m:1", "base_url": "http://llm:11434/v1"}, {"id": "c", "model": ""}]
        self.jobs.write_text(json.dumps({"jobs": ok}))
        self.assertEqual(self.p.verdict(self.agent), "ok")
        for bad in ({"model": "gpt"}, {"base_url": "https://example.com/v1"}, {"provider": "openrouter", "model": "m:1"}):
            self.jobs.write_text(json.dumps({"jobs": [*ok, bad]}))
            self.assertEqual(self.p.verdict(self.agent), "job-cloud-pin", bad)
        self.jobs.write_text("not json")
        self.assertEqual(self.p.verdict(self.agent), "job-cloud-pin")

    def test_the_first_failing_cause_in_the_order_of_the_checks(self):
        self.http.clear()
        self.cmd.update(nft=(1, ""), **{"docker inspect": (1, "")})
        self.assertEqual(self.p.verdict(self.agent), "hermes")
        self.assertEqual(self.p.verdict(self.llm), "ollama")
        self.assertEqual([c for c, _, _ in self.p.CHECKS], ["hermes", "hermes-config", "ollama", "ollama-cpu-spill", "ollama", "gtt-over-budget",
                                                           "mcp-auth-staging", "lan-drift", "egress-table", "network-rule", "job-cloud-pin", "mcp-tools-drift",
                                                       "memory-unreachable", "honcho-db", "honcho-api", "honcho-deriver", "honcho-queue", "memory-dump-stale",
                                                       "data-sync-stale"])

    def test_a_check_that_breaks_or_a_missing_configuration_is_a_cause_never_a_crash(self):
        self.p.get = lambda *_a, **_k: 1 / 0
        self.assertEqual(self.p.verdict(self.llm), "ollama")
        self.assertEqual(self.p.verdict(None), "probe-config")

    def test_it_writes_one_line_the_host_accepts(self):
        config, out = self.tmp / "probe.json", self.tmp / "heartbeat"
        config.write_text(json.dumps(self.llm))
        self.p.CONFIG, self.p.OUT = str(config), str(out)
        self.p.main()
        self.assertRegex(out.read_text(), r"\A[0-9]{10} ok\n\Z")
        # A fragment it names adds its checks; one that is missing or no mapping fails the probe.
        config.write_text(json.dumps(self.llm | {"fragments": ["hermes"]}))
        (self.tmp / "probe.d").mkdir()
        fragment = self.tmp / "probe.d/hermes.json"
        for text, want in ((json.dumps({"hermes": self.agent["hermes"]}), "ok"), ("[]", "probe-config"), (None, "probe-config")):
            fragment.write_text(text) if text else fragment.unlink()
            self.p.main()
            self.assertEqual(out.read_text().split()[1], want)
        fragment.write_text(json.dumps({"hermes": self.agent["hermes"]}))
        self.cmd["docker inspect"] = (1, "")
        self.p.main()
        self.assertEqual(out.read_text().split()[1], "hermes")
        for cause, _, _ in self.p.CHECKS:
            self.assertRegex(cause, r"\A[a-z0-9-]{1,40}\Z")
            # homelab-guest-hermes allows a second bot 20 characters.
            self.assertRegex(f"{'a' * 20}-{cause}", r"\A[a-z0-9-]{1,40}\Z")

    def two_bots(self):
        first, second = {"hermes": self.agent["hermes"]}, {"name": "helperbot", "hermes": self.agent["hermes"] | {
            "container": "helperbot", "config_guard": ["guard2"], "mcp_servers": []}}
        self.cmd.update({"docker inspect helperbot": (0, "running healthy\n"), "docker inspect hermes": (0, "running healthy\n"), "guard2": (0, "ok\n")})
        (self.tmp / "probe.d").mkdir(exist_ok=True)
        self.p.CONFIG = str(self.tmp / "probe.json")
        for name, content in (("hermes", first), ("helperbot", second)):
            (self.tmp / f"probe.d/{name}.json").write_text(json.dumps(content))
        vm = {k: self.agent[k] for k in ("lan_interface", "lan_address")} | {"fragments": ["hermes", "helperbot"]}
        return self.p.by_file(vm)

    def test_two_bots_are_each_watched(self):
        down, broken = (0, "exited\n"), (1, "")
        for failing, want in (({}, "ok"),
                              ({"docker inspect hermes": down}, "hermes"), ({"docker inspect helperbot": down}, "helperbot-hermes"),
                              ({"guard": broken}, "hermes-config"), ({"guard2": broken}, "helperbot-hermes-config"),
                              # The order is the checks', not the files': a bot that is down comes before a sign-in the other waits for.
                              ({"docker exec": broken}, "mcp-auth-staging"),
                              ({"docker exec": broken, "docker inspect helperbot": down}, "helperbot-hermes"),
                              ({"nft": broken, "docker inspect hermes": down}, "hermes"), ({"nft": broken}, "egress-table")):
            with self.subTest(failing):
                self.setUp()
                files = self.two_bots()
                self.cmd.update(failing)
                self.assertEqual(self.p.verdict(*files), want)

    def test_a_service_s_own_tables_and_its_sync(self):
        stamp = self.tmp / "synced"
        stamp.write_text("")
        mine = {"name": "helperbot", "nft_tables": ["agent-helperbot", "other"], "data_sync": {"stamp": str(stamp), "minutes": 60}}
        vm = {k: self.agent[k] for k in ("lan_interface", "lan_address")}
        run, loaded = self.p.run, {"homelab", "agent-helperbot", "other"}
        self.p.run = lambda argv, timeout=30: (0 if argv[-1] in loaded else 1, "") if argv[0] == "nft" else run(argv, timeout)
        self.assertEqual(self.p.verdict(vm, mine), "ok")
        for missing, want in (("agent-helperbot", "helperbot-network-rule"), ("other", "helperbot-network-rule"), ("homelab", "egress-table")):
            loaded.remove(missing)
            self.assertEqual(self.p.verdict(vm, mine), want)
            loaded.add(missing)
        for age, want in ((59 * 60, "ok"), (61 * 60, "helperbot-data-sync-stale")):
            os.utime(stamp, (time.time() - age,) * 2)
            self.assertEqual(self.p.verdict(vm, mine), want)
        stamp.unlink()
        self.assertEqual(self.p.verdict(vm, mine), "helperbot-data-sync-stale")

    def test_one_file_gives_the_verdict_of_one_mapping(self):
        """What the probe said when it merged the files, for every pair of failures."""
        fail = {"hermes": {"docker inspect": (1, "")}, "hermes-config": {"guard": (1, "")}, "mcp-auth-staging": {"docker exec": (1, "")},
                "lan-drift": {"ip": (1, "")}, "egress-table": {"nft": (1, "")}, "mcp-tools-drift": {"sha256sum": (1, "")}}
        order = [cause for cause, _, _ in self.p.CHECKS]
        vm = {k: v for k, v in self.agent.items() if k != "hermes"}
        for a in fail:
            for b in fail:
                with self.subTest((a, b)):
                    self.setUp()
                    self.cmd.update({**fail[a], **fail[b]})
                    want = min(a, b, key=order.index)
                    self.assertEqual(self.p.verdict(vm, {"hermes": self.agent["hermes"]}), want)
                    self.assertEqual(self.p.verdict(self.agent), want)


if __name__ == "__main__":
    unittest.main()
