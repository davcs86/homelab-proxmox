#!/usr/bin/env bash
# root-only.sh <site-file.json> <guest> [--check], as root on the node holding the guest: adds what root_only lists and
# the guest lacks, never removes, never restarts. --check changes nothing and exits 1 on any difference, either way.
# Needs compat-check.py beside it and ../schemas/site.schema.json; every input is checked before anything is written.
set -euo pipefail
{ [ "$#" -ge 2 ] && [ "$#" -le 3 ] && [ "${3:---check}" = --check ]; } \
  || { echo "usage: root-only.sh <site-file.json> <guest> [--check]" >&2; exit 2; }
here="$(cd "$(dirname "$0")" && pwd)"
exec python3 -I - "$here" "$@" <<'PY'
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

LXC_DIR, LOCK_DIR = "/etc/pve/lxc", "/run/lock/lxc"
TUN = ["lxc.cgroup2.devices.allow: c 10:200 rwm", "lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file"]
HOSTPCI_SLOTS = 16
BIND = re.compile(r"bind:((?:/[A-Za-z0-9._-]+)+):((?:/[A-Za-z0-9._-]+)+)")  # stricter than the schema: no = , ; or quote
TOKEN_FEATURES = {"nesting"}  # the API token sets these (the site's features), not root

here, site_file, name = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
check = len(sys.argv) > 4


def refuse(why):
    sys.exit(f"root-only: {why}; nothing changed")


try:
    defs = json.loads((here.parent / "schemas/site.schema.json").read_text())["$defs"]
    spec = importlib.util.spec_from_file_location("compat_check", here / "compat-check.py")
    compat = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compat)
    site = json.load(open(site_file))
    path_problems = compat.host_path_problems(site)
except Exception as e:  # noqa: BLE001  fail closed on any unreadable input
    refuse(f"the schema, compat-check.py or the site file is unreadable ({type(e).__name__})")
if path_problems:
    refuse("the site file fails compat-check's host-path rules: " + ", ".join(p for p, _ in path_problems))
if not re.fullmatch(defs["name"]["pattern"], name):
    refuse("the guest's name is not plain")
guest = next((g for g in site.get("guests", []) if isinstance(g, dict) and g.get("name") == name), None)
if guest is None:
    refuse(f"{name} is not a guest of the site")
vmid, kind, items = guest.get("vmid"), guest.get("kind"), guest.get("root_only", [])
if type(vmid) is not int or vmid <= 0 or kind not in ("lxc", "vm") or not isinstance(items, list):
    refuse(f"{name}'s vmid, kind or root_only is malformed")
lxc_any = defs["root_only_lxc"]["anyOf"]


def allowed(item):
    if not isinstance(item, str):
        return False
    if kind == "vm":
        return bool(re.fullmatch(defs["root_only_vm"]["pattern"], item))
    if item.startswith("bind:") and not BIND.fullmatch(item):
        return False
    return any(item in a.get("enum", []) or ("pattern" in a and re.fullmatch(a["pattern"], item)) for a in lxc_any)


bad = [i for i, item in enumerate(items) if not allowed(item)]
if bad:
    refuse(f"{name}: root_only item(s) {bad} do not match the schema")
if not items and not check:
    sys.exit(0)


def config(tool):
    out = subprocess.run([tool, "config", str(vmid)], capture_output=True, text=True, check=True).stdout
    return dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)


def words(line):
    key, _, value = line.partition(":")
    return key.strip(), value.split()


def pci_ids(value):
    """The PCI ids a hostpci value names (domain added; a whole device has no function); mapping= read for this node."""
    first = value.split(",")[0]
    if first.startswith("mapping="):
        out = subprocess.run(["pvesh", "get", f"/cluster/mapping/pci/{first[8:]}", "--output-format", "json"],
                             capture_output=True, text=True, check=True).stdout
        node = os.uname().nodename.split(".")[0]
        entries = [dict(kv.split("=", 1) for kv in m.split(",") if "=" in kv) for m in json.loads(out).get("map", [])]
        ids = [i for e in entries if e.get("node") == node for i in e.get("path", "").split(";") if i]
        if not ids:
            refuse(f"{name}: mapping {first[8:]} names no device on this node")
    else:
        ids = first.removeprefix("host=").split(";")
    return {i if re.match(r"^[0-9a-f]{4}:", i) else "0000:" + i for i in ids}


def covers(have, want):
    return have == want or "." not in have and want.startswith(have + ".")


def device(i):
    return i.split(".")[0]


missing, extra, features_new, lines_new, pci_new = [], [], None, [], {}
cfg = config("pct" if kind == "lxc" else "qm")
for key in ("hookscript", "args"):
    if key in cfg:
        extra.append(key)
if kind == "lxc":
    path = f"{LXC_DIR}/{vmid}.conf"
    with open(path) as f:
        main = f.read().split("\n[", 1)[0].splitlines()
    raw = [line for line in main if line.startswith("lxc.")]
    have = [words(line) for line in raw]
    feats = dict(f.split("=", 1) for f in cfg.get("features", "").split(",") if "=" in f)
    mounts = [m for m in feats.get("mount", "").split(";") if m]
    dev_tun = [k for k, v in cfg.items() if re.fullmatch(r"dev\d+", k) and v.split(",")[0].removeprefix("path=") == "/dev/net/tun"]
    accounted = set()
    for item in items:
        if item in ("keyctl", "fuse"):
            if feats.get(item) != "1":
                feats[item] = "1"
                missing.append(item)
        elif item.startswith("mount:"):
            if item[6:] not in mounts:
                mounts.append(item[6:])
                feats["mount"] = ";".join(mounts)
                missing.append(item)
        elif item == "tun":
            accounted |= {i for i, w in enumerate(have) if w in [words(t) for t in TUN]}
            if dev_tun:
                continue
            want = [line for line in TUN if words(line) not in have]
            if want:
                lines_new += want
                missing.append(item)
        else:
            host, target = BIND.fullmatch(item).groups()
            found = [i for i, (k, v) in enumerate(have) if k == "lxc.mount.entry" and len(v) > 1 and v[0] == host
                     and v[1].lstrip("/") == target.lstrip("/")]
            accounted |= set(found)
            if not found:
                lines_new.append(f"lxc.mount.entry: {host} {target.lstrip('/')} none bind,create=dir 0 0")
                missing.append(item)
    listed_mounts = {i[6:] for i in items if i.startswith("mount:")}
    extra += [k for k in ("keyctl", "fuse") if feats.get(k) == "1" and k not in items]
    extra += [f"mount:{m}" for m in mounts if m not in listed_mounts]
    extra += [f"feature:{k}" for k, v in feats.items() if k not in TOKEN_FEATURES | {"keyctl", "fuse", "mount"} and v not in ("0", "")]
    tun_lines = [i for i, w in enumerate(have) if w in [words(t) for t in TUN]]
    if "tun" not in items and (dev_tun or tun_lines):
        extra.append("tun")
        accounted |= set(tun_lines)
    extra += [k for k in cfg if re.fullmatch(r"dev\d+", k) and k not in dev_tun]
    extra += [k for k, v in cfg.items() if re.fullmatch(r"mp\d+", k) and re.match(r"(volume=)?/", v)]
    extra += [have[i][0] for i in range(len(have)) if i not in accounted]
    if any(i in ("keyctl", "fuse") or i.startswith("mount:") for i in missing):
        features_new = ",".join(f"{k}={v}" for k, v in feats.items())
else:
    used = {k: pci_ids(v) for k, v in cfg.items() if re.fullmatch(r"hostpci\d+", k)}
    matched = set()
    for item in items:
        want = next(iter(pci_ids(item[8:])))
        slots = [k for k, ids in used.items() if any(covers(h, want) for h in ids)]
        if slots:
            matched |= set(slots)
            continue
        clash = [k for k, ids in used.items() if any(device(h) == device(want) for h in ids)]
        if clash:
            refuse(f"{name}: {item} overlaps {', '.join(clash)} without being passed through by it")
        slot = next((f"hostpci{i}" for i in range(HOSTPCI_SLOTS) if f"hostpci{i}" not in used), None)
        if slot is None:
            refuse(f"{name}: no free hostpci slot for {item}")
        used[slot] = {want}
        matched.add(slot)
        pci_new[slot] = item[8:]
        missing.append(item)
    extra += sorted(k for k in used if k not in matched)

if check:
    for item in missing:
        print(f"missing {name} {item}")
    for item in extra:
        print(f"extra {name} {item}")
    sys.exit(1 if missing or extra else 0)
if not missing:
    sys.exit(0)
if "lock" in cfg:
    refuse(f"{name} is locked ({cfg['lock']})")
if features_new is not None:
    subprocess.run(["pct", "set", str(vmid), "--features", features_new], check=True)
for slot, dev in pci_new.items():
    subprocess.run(["qm", "set", str(vmid), f"--{slot}", dev], check=True)
if lines_new:
    # pct's own lock for this guest; raw lxc.* lines (pct set takes none) go to the main section, by rename on pmxcfs.
    with open(f"{LOCK_DIR}/pve-config-{vmid}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(path) as f:
            text = f.read()
        head, sep, rest = text.partition("\n[")
        head = head.rstrip("\n") + "\n" + "".join(line + "\n" for line in lines_new)
        tmp = f"{path}.tmp.{os.getpid()}"
        try:
            with open(tmp, "w") as f:
                f.write(head + ("\n[" + rest if sep else ""))
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
for item in missing:
    print(f"added {name} {item}")
print(f"pending-restart {name}")
PY
