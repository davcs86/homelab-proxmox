#!/usr/bin/env bash
# root-only.sh <site-file.json> <guest> [--check], as root on the node holding the guest: adds what root_only lists and
# the guest lacks, never removes, never restarts. --check changes nothing and exits 1 on any difference.
set -euo pipefail
[ "$#" -ge 2 ] && [ "$#" -le 3 ] && [ "${3:---check}" = --check ] \
  || { echo "usage: root-only.sh <site-file.json> <guest> [--check]" >&2; exit 2; }
exec python3 - "$@" <<'PY'
import fcntl
import json
import re
import subprocess
import sys

LXC_DIR, LOCK_DIR = "/etc/pve/lxc", "/run/lock/lxc"
TUN = ["lxc.cgroup2.devices.allow: c 10:200 rwm", "lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file"]
HOSTPCI_SLOTS = 16

site_file, name = sys.argv[1], sys.argv[2]
check = len(sys.argv) > 3
site = json.load(open(site_file))
guest = next((g for g in site.get("guests", []) if g.get("name") == name), None)
if guest is None:
    sys.exit(f"root-only: {name} is not a guest of {site.get('site')}")
items, vmid, kind = guest.get("root_only", []), int(guest["vmid"]), guest["kind"]
if not items:
    sys.exit(0)


def config(tool):
    out = subprocess.run([tool, "config", str(vmid)], capture_output=True, text=True, check=True).stdout
    return dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)


def words(line):
    key, _, value = line.partition(":")
    return key.strip(), value.split()


def pci(value):
    """The PCI ids a hostpci value names, each with its domain."""
    ids = value.split(",")[0].removeprefix("host=").split(";")
    return {i if re.match(r"^[0-9a-f]{4}:", i) else "0000:" + i for i in ids}


missing, features_new, lines_new, pci_new = [], None, [], {}
if kind == "lxc":
    cfg = config("pct")
    path = f"{LXC_DIR}/{vmid}.conf"
    with open(path) as f:
        main = f.read().split("\n[", 1)[0].splitlines()
    have = [words(line) for line in main if line.startswith("lxc.")]
    feats = dict(f.split("=", 1) for f in cfg.get("features", "").split(",") if "=" in f)
    mounts = [m for m in feats.get("mount", "").split(";") if m]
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
            if any(re.fullmatch(r"dev\d+", k) and v.split(",")[0].removeprefix("path=") == "/dev/net/tun" for k, v in cfg.items()):
                continue
            want = [line for line in TUN if words(line) not in have]
            if want:
                lines_new += want
                missing.append(item)
        elif item.startswith("bind:"):
            host, target = item[5:].split(":")
            if not any(k == "lxc.mount.entry" and len(v) > 1 and v[0] == host and v[1].lstrip("/") == target.lstrip("/") for k, v in have):
                lines_new.append(f"lxc.mount.entry: {host} {target.lstrip('/')} none bind,create=dir 0 0")
                missing.append(item)
        else:
            sys.exit(f"root-only: {name}: {item} is not an LXC root-only setting")
    if any(i in ("keyctl", "fuse") or i.startswith("mount:") for i in missing):
        features_new = ",".join(f"{k}={v}" for k, v in feats.items())
elif kind == "vm":
    cfg = config("qm")
    used = {k: pci(v) for k, v in cfg.items() if re.fullmatch(r"hostpci\d+", k)}
    for item in items:
        if not item.startswith("hostpci:"):
            sys.exit(f"root-only: {name}: {item} is not a VM root-only setting")
        if any(pci(item[8:]) <= ids for ids in used.values()):
            continue
        slot = next((f"hostpci{i}" for i in range(HOSTPCI_SLOTS) if f"hostpci{i}" not in used), None)
        if slot is None:
            sys.exit(f"root-only: {name}: no free hostpci slot for {item}")
        used[slot] = pci(item[8:])
        pci_new[slot] = item[8:]
        missing.append(item)
else:
    sys.exit(f"root-only: {name}: unknown kind {kind}")

if check:
    for item in missing:
        print(f"missing {name} {item}")
    sys.exit(1 if missing else 0)
if not missing:
    sys.exit(0)
if "lock" in cfg:
    sys.exit(f"root-only: {name} is locked ({cfg['lock']}); nothing changed")
if features_new is not None:
    subprocess.run(["pct", "set", str(vmid), "--features", features_new], check=True)
for slot, dev in pci_new.items():
    subprocess.run(["qm", "set", str(vmid), f"--{slot}", dev], check=True)
if lines_new:
    # pct's own lock for this guest; raw lxc.* lines go to the main section, rewritten in place (pmxcfs).
    with open(f"{LOCK_DIR}/pve-config-{vmid}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(path) as f:
            text = f.read()
        head, sep, rest = text.partition("\n[")
        head = head.rstrip("\n") + "\n" + "".join(line + "\n" for line in lines_new)
        with open(path, "w") as f:
            f.write(head + ("\n[" + rest if sep else ""))
for item in missing:
    print(f"added {name} {item}")
print(f"pending-restart {name}")
PY
