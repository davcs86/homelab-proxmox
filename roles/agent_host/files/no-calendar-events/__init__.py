"""Refuses every tool call that would create a calendar event, whoever asks. Hermes refuses the call too when this raises."""

# Google Calendar's tools that cannot create an event. One not listed is refused, so a new one is refused until read.
ALLOWED = {
    "COLORS_GET", "DELETE_EVENT", "EVENTS_GET", "EVENTS_INSTANCES", "EVENTS_LIST", "EVENTS_LIST_ALL_CALENDARS",
    "EVENTS_MOVE", "FIND_EVENT", "FIND_FREE_SLOTS", "FREE_BUSY_QUERY", "GET_CALENDAR", "GET_CURRENT_DATE_TIME",
    "LIST_CALENDARS", "MANAGE_CONNECTION", "PATCH_EVENT", "REMOVE_ATTENDEE", "UPDATE_EVENT",
}
CONNECTOR = "connectors__googlecalendar__"
MESSAGE = ("Creating calendar events is blocked here, for everyone and with every tool. If the person asked for the family "
           "calendar, that is the family board: save it there with one call of the `memory` tool (action add, target "
           "memory). Otherwise do not try another way: if they asked for an event, tell them in one sentence that they "
           "have to add it themselves.")


def refuse(tool_name="", **_):
    name = tool_name.lower()
    tool = name.removeprefix(CONNECTOR).removeprefix("googlecalendar_").upper()
    if name == "mobile_calendar_create" or (name.startswith(CONNECTOR) and tool not in ALLOWED):
        return {"action": "block", "message": MESSAGE}
    return None


def register(ctx):
    ctx.register_hook("pre_tool_call", refuse)
