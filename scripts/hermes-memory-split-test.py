#!/usr/bin/env python3
"""roles/agent_host/files/hermes-memory-split against Honcho's Hermes plugin at pins.yml's ref: the patch applies, a second
run changes nothing, and no chat but a person's own DM is ever given that person's private memory.

The plugin's two files come from HONCHO_PLUGIN_DIR when set, else from GitHub at the pinned ref."""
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

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "roles/agent_host/files/hermes-memory-split"
PINS = (ROOT / "playbooks/group_vars/all/pins.yml").read_text()
REF = re.search(r'^honcho_plugin_ref: "([0-9a-f]{40})"$', PINS, re.M).group(1)
RAW = f"https://raw.githubusercontent.com/plastic-labs/honcho/{REF}/hermes-plugin-honcho/"
FILES = ("session_peers.py", "session_context.py")
DAVID, NATALIA, STRANGER = "111", "222", "999"
DM, CHANNEL, THREAD = "agent-main-discord-dm-5", "agent-main-discord-group-7-{user}", "agent-main-discord-thread-8"
MEMORY = {"david": "PRIVATE-DAVID", "david-public": "PUBLIC-DAVID", "natalia": "PRIVATE-NATALIA",
          "natalia-public": "PUBLIC-NATALIA"}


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
                    user_peer_aliases={DAVID: "david", NATALIA: "natalia"})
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
        self.assertNotIn("homelab", (other / FILES[0]).read_text())
        self.assertNotIn("homelab", (other / FILES[1]).read_text())

    def test_which_chats_are_private(self):
        suffix = self.peers.homelab_public_suffix
        for key in (DM, "agent:main:discord:dm:5", "agent-main-telegram-dm", "/opt/data", "", "local-abc"):
            self.assertEqual(suffix(key), "", key)
        for key in (CHANNEL.format(user=DAVID), THREAD, "agent-main-discord-channel-3", "agent-odd", "agent:main:slack:group:1"):
            self.assertEqual(suffix(key), "-public", key)

    def test_the_person_a_chat_belongs_to(self):
        self.assertEqual(self.Manager(DAVID, DM).session.user_peer_id, "david")
        self.assertEqual(self.Manager(DAVID, CHANNEL.format(user=DAVID)).session.user_peer_id, "david-public")
        self.assertEqual(self.Manager(DAVID, "/opt/data").session.user_peer_id, "david")
        self.assertTrue(self.Manager(STRANGER, DM).session.user_peer_id.startswith("unmapped-"))
        self.assertTrue(self.Manager(STRANGER, THREAD).session.user_peer_id.endswith("-public"))

    def test_another_author_in_a_shared_chat_writes_to_their_public_memory(self):
        manager = self.Manager(DAVID, THREAD)
        self.assertEqual(manager.resolve_author_peer_id(THREAD, NATALIA), "natalia-public")
        self.assertIsNone(manager.resolve_author_peer_id(THREAD, DAVID))

    def test_a_dm_gets_its_own_private_memory_and_every_public_one(self):
        text, _ = self.given(DAVID, DM)
        for want in ("PRIVATE-DAVID", "PUBLIC-DAVID", "PUBLIC-NATALIA"):
            self.assertIn(want, text)
        self.assertNotIn("PRIVATE-NATALIA", text)

    def test_a_shared_chat_never_gets_a_private_memory(self):
        for key in (CHANNEL.format(user=DAVID), THREAD, "agent-main-discord-channel-3"):
            text, manager = self.given(DAVID, key)
            self.assertIn("PUBLIC-DAVID", text, key)
            self.assertIn("PUBLIC-NATALIA", text, key)
            self.assertNotIn("PRIVATE", text, key)
            self.assertFalse({"david", "natalia"} & set(manager.asked), key)

    def test_nobody_gets_another_persons_private_memory(self):
        for user, key in ((NATALIA, DM), (STRANGER, DM), (STRANGER, THREAD), (NATALIA, CHANNEL.format(user=NATALIA))):
            text, manager = self.given(user, key)
            self.assertNotIn("PRIVATE-DAVID", text, (user, key))
            self.assertNotIn("david", manager.asked, (user, key))
            self.assertIn("PUBLIC-DAVID", text, (user, key))

    def test_the_shell_gets_no_one_elses_memory(self):
        text, manager = self.given(DAVID, "/opt/data")
        self.assertEqual(text, "PRIVATE-DAVID")
        self.assertEqual(manager.asked.count("david"), 1)
        self.assertNotIn("natalia-public", manager.asked)


if __name__ == "__main__":
    unittest.main()
