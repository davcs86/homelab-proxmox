#!/usr/bin/env python3
"""roles/agent_host/files/hermes-memory-split against Honcho's Hermes plugin at pins.yml's ref: the patch applies, a second
run changes nothing, no chat but a person's own DM is ever given that person's private memory, and channel history is
not saved.

The plugin's files come from HONCHO_PLUGIN_DIR when set, else from GitHub at the pinned ref."""
import ast
import importlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "roles/agent_host/files/hermes-memory-split"
PINS = (ROOT / "playbooks/group_vars/all/pins.yml").read_text()
REF = re.search(r'^honcho_plugin_ref: "([0-9a-f]{40})"$', PINS, re.M).group(1)
RAW = f"https://raw.githubusercontent.com/plastic-labs/honcho/{REF}/hermes-plugin-honcho/"
HERMES = re.search(r'^hermes_version: "([0-9.]+)"$', PINS, re.M).group(1)
HERMES_RAW = f"https://raw.githubusercontent.com/NousResearch/hermes-agent/v{HERMES}/"
FILES = ("session_peers.py", "session_context.py", "__init__.py")
ALICE, BOB, STRANGER = "111", "222", "999"
DM, CHANNEL, THREAD = "agent-main-discord-dm-5", "agent-main-discord-group-7-{user}", "agent-main-discord-thread-8"
MEMORY = {"alice": "PRIVATE-ALICE", "alice-public": "PUBLIC-ALICE", "bob": "PRIVATE-BOB",
          "bob-public": "PUBLIC-BOB"}


def fetch(folder: Path) -> None:
    source = os.environ.get("HONCHO_PLUGIN_DIR")
    for name in FILES:
        if source:
            shutil.copy(Path(source) / name, folder / name)
        else:
            with urllib.request.urlopen(RAW + name, timeout=60) as answer:
                (folder / name).write_bytes(answer.read())


def patch(folder: Path) -> str:
    run = subprocess.run([sys.executable, str(SCRIPT), str(folder), "-public"], capture_output=True, text=True, check=False)
    if run.returncode:
        raise AssertionError(run.stderr)
    return run.stdout.strip()


class Split(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="split-"))
        cls.plugin = cls.tmp / "hlplug"
        cls.plugin.mkdir()
        fetch(cls.plugin)
        cls.upstream = {name: (cls.plugin / name).read_text() for name in FILES}
        cls.first = patch(cls.plugin)
        cls.patched = {name: (cls.plugin / name).read_text() for name in FILES}
        cls.second = patch(cls.plugin)
        # The real one imports Hermes; its sync_turn is run on its own below.
        (cls.plugin / "__init__.py").write_text("")
        (cls.plugin / "session_auth.py").write_text("class HonchoAuthError(Exception):\n    pass\n")
        sys.path.insert(0, str(cls.tmp))
        peers = importlib.import_module("hlplug.session_peers")
        context = importlib.import_module("hlplug.session_context")

        class Manager(context.SessionContextMixin, peers.SessionPeersMixin):
            """The two patched mixins over a dictionary instead of Honcho."""
            _sessions_cache: dict = {}
            _context_tokens = 0

            def __init__(self, user, key):
                self._config = types.SimpleNamespace(
                    peer_name="", pin_peer_name=False, runtime_peer_prefix="unmapped-",
                    user_peer_aliases={ALICE: "alice", BOB: "bob"})
                self._runtime_user_peer_name, self._runtime_user_peer_name_alt = user, None
                self.asked = []
                self.session = types.SimpleNamespace(
                    key=key, user_peer_id=self._resolve_user_peer_id(key), assistant_peer_id="hermes", honcho_session_id=key)

            def _cached_session(self, key):
                return self.session

            def _ai_observes_others(self, session):
                return False

            def _peer_context_strings(self, peer_id, search_query=None, *, target=None):
                self.asked.append(peer_id)
                return MEMORY.get(peer_id, ""), ""

        cls.peers, cls.Manager = peers, Manager

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(cls.tmp))
        shutil.rmtree(cls.tmp)

    def given(self, user, key):
        manager = self.Manager(user, key)
        return manager.get_prefetch_context(key, "anything").get("representation", ""), manager

    def test_patch_applies_once_and_keeps_the_originals(self):
        self.assertEqual(self.first, "patched")
        self.assertEqual(self.second, "")
        for name in FILES:
            if name != "__init__.py":
                self.assertEqual((self.plugin / name).read_text(), self.patched[name])
            self.assertEqual((self.plugin / (name + ".orig")).read_text(), self.upstream[name])
            self.assertNotEqual(self.patched[name], self.upstream[name])

    def test_a_changed_plugin_fails_and_changes_nothing(self):
        other = self.tmp / "other"
        other.mkdir()
        for name in FILES:
            (other / name).write_text(self.upstream[name].replace("def _resolve_user_peer_id", "def _renamed"))
        run = subprocess.run([sys.executable, str(SCRIPT), str(other), "-public"], capture_output=True, text=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        for name in FILES:
            self.assertNotIn("homelab", (other / name).read_text())

    def test_which_chats_are_private(self):
        suffix = self.peers.homelab_public_suffix
        for key in (DM, "agent:main:discord:dm:5", "agent-main-telegram-dm", "/opt/data", "", "local-abc"):
            self.assertEqual(suffix(key), "", key)
        for key in (CHANNEL.format(user=ALICE), THREAD, "agent-main-discord-channel-3", "agent-odd", "agent:main:slack:group:1"):
            self.assertEqual(suffix(key), "-public", key)

    def test_the_person_a_chat_belongs_to(self):
        self.assertEqual(self.Manager(ALICE, DM).session.user_peer_id, "alice")
        self.assertEqual(self.Manager(ALICE, CHANNEL.format(user=ALICE)).session.user_peer_id, "alice-public")
        self.assertEqual(self.Manager(ALICE, "/opt/data").session.user_peer_id, "alice")
        self.assertTrue(self.Manager(STRANGER, DM).session.user_peer_id.startswith("unmapped-"))
        self.assertTrue(self.Manager(STRANGER, THREAD).session.user_peer_id.endswith("-public"))

    def test_another_author_in_a_shared_chat_writes_to_their_public_memory(self):
        manager = self.Manager(ALICE, THREAD)
        self.assertEqual(manager.resolve_author_peer_id(THREAD, BOB), "bob-public")
        self.assertIsNone(manager.resolve_author_peer_id(THREAD, ALICE))

    def test_a_dm_gets_its_own_private_memory_and_every_public_one(self):
        text, _ = self.given(ALICE, DM)
        for want in ("PRIVATE-ALICE", "PUBLIC-ALICE", "PUBLIC-BOB"):
            self.assertIn(want, text)
        self.assertNotIn("PRIVATE-BOB", text)

    def test_a_shared_chat_never_gets_a_private_memory(self):
        for key in (CHANNEL.format(user=ALICE), THREAD, "agent-main-discord-channel-3"):
            text, manager = self.given(ALICE, key)
            self.assertIn("PUBLIC-ALICE", text, key)
            self.assertIn("PUBLIC-BOB", text, key)
            self.assertNotIn("PRIVATE", text, key)
            self.assertFalse({"alice", "bob"} & set(manager.asked), key)

    def test_nobody_gets_another_persons_private_memory(self):
        for user, key in ((BOB, DM), (STRANGER, DM), (STRANGER, THREAD), (BOB, CHANNEL.format(user=BOB))):
            text, manager = self.given(user, key)
            self.assertNotIn("PRIVATE-ALICE", text, (user, key))
            self.assertNotIn("alice", manager.asked, (user, key))
            self.assertIn("PUBLIC-ALICE", text, (user, key))

    def test_the_shell_gets_no_one_elses_memory(self):
        text, manager = self.given(ALICE, "/opt/data")
        self.assertEqual(text, "PRIVATE-ALICE")
        self.assertEqual(manager.asked.count("alice"), 1)
        self.assertNotIn("bob-public", manager.asked)

    def saved(self, text):
        """What the patched plugin's own sync_turn saves of a turn's message."""
        tree = ast.parse(self.patched["__init__.py"])
        turn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "sync_turn")
        scope = {"__package__": "hlplug", "Optional": Optional, "Dict": Dict, "Any": Any, "sanitize_context": lambda t: t,
                 "_is_internal_gateway_turn": lambda t: False}
        exec(compile(ast.Module([turn], []), "sync_turn", "exec"), scope)  # noqa: S102 - the pinned plugin's code
        kept = []
        session = types.SimpleNamespace(add_message=lambda role, chunk, **kw: kept.append((role, chunk)))
        manager = types.SimpleNamespace(get_or_create=lambda key: session, save=lambda s: None,
                                        resolve_author_peer_id=lambda *a: None)
        provider = types.SimpleNamespace(
            _writes_enabled=lambda: True, _ready_or_kick_init=lambda: True, _config=None, _turn_author={}, _manager=manager,
            _session_key=CHANNEL, _sync_thread=None, _chunk_message=lambda t, limit: [t], _spawn_write=lambda run, *a: run())
        scope["sync_turn"](provider, text, "the answer")
        self.assertEqual(kept[-1], ("assistant", "the answer"))
        return [chunk for role, chunk in kept if role == "user"]

    def test_channel_history_is_not_saved(self):
        recent = "[Recent channel messages]\n[Bob] BOBS-WORDS\n[Ann] more"
        unverified = "[Messages prefixed with [unverified] are from people whose identity hasn't been confirmed.]"
        around = "[Context around the replied-to message]\n[Bob] BOBS-WORDS"
        mark = "\n\n[New message]\n"
        for text, want in (
            (recent + mark + "my own\n\ntwo parts", ["my own\n\ntwo parts"]),
            (unverified + "\n\n" + recent + mark + "mine", ["mine"]),
            (around + "\n\n" + recent + mark + "mine", ["mine"]),
            ("[A note]\n\n" + recent + mark + "mine", ["[A note]\n\nmine"]),
            # a marker typed in the channel does not let the rest of the history through
            (recent + mark + "BOBS-WORDS typed this" + mark + "mine", ["mine"]),
            (recent + "\n\n[New message]", []),
        ):
            self.assertEqual(self.saved(text), want, text)

    def test_a_message_without_history_is_saved_whole(self):
        for text in ("remember my size", "about [Recent channel messages] in general", "a\n\n[New message]\nb"):
            self.assertEqual(self.saved(text), [text])

    def test_the_pinned_hermes_writes_history_that_way(self):
        for path, wants in (
            ("gateway/run_inbound.py", ['f"{event.channel_context}\\n\\n[New message]\\n{message_text}"']),
            ("plugins/platforms/discord/adapter.py", ['"[Messages prefixed with [unverified] are ', '"[Context around the replied-to message]\\n"',
                                                      '"[Recent channel messages]\\n"']),
        ):
            with urllib.request.urlopen(HERMES_RAW + path, timeout=60) as answer:
                source = answer.read().decode()
            for want in wants:
                self.assertEqual(source.count(want), 1, (path, want))


if __name__ == "__main__":
    unittest.main()
