#!/usr/bin/env bash
# log-guard.sh <log> <secrets.json>: fails when any string in secrets.json (at any depth) appears in the log; names the
# line, never the value. A value under 8 characters, or an unreadable file, fails it too: the guard fails closed.
set -euo pipefail
[ "$#" -eq 2 ] || { echo "usage: log-guard.sh <log> <secrets.json>" >&2; exit 2; }
exec python3 - "$1" "$2" <<'PY'
import json
import sys

MIN = 8


def strings(v):
    if isinstance(v, dict):
        for x in v.values():
            yield from strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from strings(x)
    elif isinstance(v, str) and v:
        yield v


try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as f:
        log = f.read()
    with open(sys.argv[2], encoding="utf-8") as f:
        values = sorted(set(strings(json.load(f))))
except (OSError, ValueError) as e:
    sys.exit(f"log-guard: cannot read the log or the values ({type(e).__name__}); failing closed")
if any(len(v) < MIN for v in values):
    sys.exit(f"log-guard: a decrypted value is shorter than {MIN} characters and cannot be told from ordinary text")
lines = set()
for v in values:
    at = log.find(v)
    while at >= 0:
        lines.add(log.count("\n", 0, at) + 1)
        at = log.find(v, at + 1)
if lines:
    print(f"log-guard: a decrypted value appears in the log at line {', line '.join(map(str, sorted(lines)))}; the log is withheld")
    sys.exit(1)
PY
