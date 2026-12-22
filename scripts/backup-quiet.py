#!/usr/bin/env python3
"""backup-quiet.py <OnCalendar> [<UTC ISO time>]: exits 0 when the time (default: now) is outside the edge's push window,
15 minutes before to 45 minutes after each time of backup_schedule; 1 inside it, with the reason. Accepts only
`*-*-* H[,H…]:MM:SS UTC` and fails closed (1) on any other schedule or an unreadable time."""
import re
import sys
from datetime import datetime, timedelta, timezone

SCHEDULE = re.compile(r"\*-\*-\* ([0-9]{1,2}(?:,[0-9]{1,2})*):([0-9]{2}):([0-9]{2}) UTC")
# RandomizedDelaySec=10m and the run itself fit in the 45 minutes after.
BEFORE, AFTER = timedelta(minutes=15), timedelta(minutes=45)


def refuse(why):
    sys.exit(f"backup-quiet: {why}; refusing to run")


def main():
    if len(sys.argv) not in (2, 3):
        refuse("usage: backup-quiet.py <OnCalendar> [<UTC ISO time>]")
    m = SCHEDULE.fullmatch(sys.argv[1])
    hours = [int(h) for h in m.group(1).split(",")] if m else []
    if not m or any(h > 23 for h in hours) or int(m.group(2)) > 59 or int(m.group(3)) > 59:
        refuse(f"backup_schedule {sys.argv[1]!r} is not '*-*-* H[,H...]:MM:SS UTC'")
    try:
        now = datetime.fromisoformat(sys.argv[2]) if len(sys.argv) == 3 else datetime.now(timezone.utc)
    except ValueError:
        refuse(f"{sys.argv[2]!r} is not an ISO time")
    now = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    for day in (now.date() - timedelta(days=1), now.date(), now.date() + timedelta(days=1)):
        for h in hours:
            push = datetime(day.year, day.month, day.day, h, int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            if push - BEFORE <= now < push + AFTER:
                refuse(f"{now:%H:%M} UTC is in the edge's push window ({push - BEFORE:%H:%M} to {push + AFTER:%H:%M} UTC, "
                       f"around the push at {push:%H:%M}); run after {push + AFTER:%H:%M} UTC")
    print(f"backup-quiet: {now:%H:%M} UTC is outside the edge's push window")


if __name__ == "__main__":
    main()
