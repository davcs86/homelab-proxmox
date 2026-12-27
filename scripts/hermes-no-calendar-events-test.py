#!/usr/bin/env python3
"""roles/agent_host/files/no-calendar-events: what creates a calendar event is refused, what cannot is let through."""
import importlib.util
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "roles/agent_host/files/no-calendar-events/__init__.py"
spec = importlib.util.spec_from_file_location("no_calendar_events", PLUGIN)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
HOOKS = {}
plugin.register(type("Ctx", (), {"register_hook": staticmethod(HOOKS.__setitem__)}))
GOOGLE = "connectors__googlecalendar__"


def blocked(name: str) -> bool:
    answer = HOOKS["pre_tool_call"](tool_name=name, args={}, session_id="s")
    if answer is None:
        return False
    assert answer["action"] == "block" and answer["message"], answer  # Hermes ignores a block without a message
    return True


class Block(unittest.TestCase):
    def test_what_creates_events_is_refused(self):
        for tool in ("CREATE_EVENT", "QUICK_ADD", "EVENTS_IMPORT", "BATCH_EVENTS"):
            for name in (GOOGLE + tool, GOOGLE + "GOOGLECALENDAR_" + tool, "connectors__GoogleCalendar__" + tool.lower()):
                self.assertTrue(blocked(name), name)
        self.assertTrue(blocked("mobile_calendar_create"))

    def test_an_unknown_calendar_tool_is_refused(self):
        self.assertTrue(blocked(GOOGLE + "SOMETHING_NEW"))

    def test_reading_changing_and_deleting_still_work(self):
        for tool in ("EVENTS_LIST", "LIST_CALENDARS", "FIND_EVENT", "PATCH_EVENT", "UPDATE_EVENT", "DELETE_EVENT"):
            self.assertFalse(blocked(GOOGLE + tool), tool)

    def test_other_tools_are_left_alone(self):
        for name in ("memory", "tool_call", "mobile_calendar_events", "mobile_reminder_create", "connectors__gmail__SEND_EMAIL"):
            self.assertFalse(blocked(name), name)


if __name__ == "__main__":
    unittest.main()
