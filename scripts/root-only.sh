#!/usr/bin/env bash
# root-only.sh <site-file.json> <guest> [--check], as root on the node holding the guest: adds what root_only lists and
# the guest lacks, never removes, never restarts. --check changes nothing and exits 1 on any difference, either way.
# A contained guest also gets its firewall file (guest-firewall.py) and firewall=1 on its NIC, rewritten when they differ.
# Needs compat-check.py and guest-firewall.py beside it and ../schemas/site.schema.json; inputs are checked before any write.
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

LXC_DIR, LOCK_DIR, FW_DIR = "/etc/pve/lxc", "/run/lock/lxc", "/etc/pve/firewall"
DEV = re.compile(r"dev:(/dev/dri/renderD[0-9]{1,3})(?::gid=([0-9]{1,5}))?")
DEV_SLOTS = 256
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
    spec = importlib.util.spec_from_file_location("guest_firewall", here / "guest-firewall.py")
    guest_firewall = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guest_firewall)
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
contained = guest.get("contained") is True
if not items and not contained and not check:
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


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def fw_option(text, key):
    """The value of an [OPTIONS] key of a Proxmox firewall file, or None."""
    section = None
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line.strip("[]").split()[0].upper() if line.strip("[]").split() else None
        elif section == "OPTIONS" and ":" in line and line.split(":", 1)[0].strip().lower() == key:
            return line.split(":", 1)[1].strip()
    return None


def switch_problems():
    """Why this node does not filter its guests' NICs while leaving the host itself unfiltered."""
    node = os.uname().nodename.split(".")[0]
    cluster, host = read(f"{FW_DIR}/cluster.fw"), read(f"/etc/pve/nodes/{node}/host.fw")
    out = []
    if fw_option(cluster, "enable") != "1":
        out.append("datacenter-firewall-off")
    if fw_option(host, "enable") != "0":
        out.append("host-firewall-not-off")
    if fw_option(host, "nftables") == "1":
        out.append("host-firewall-nftables")
    status = subprocess.run(["pve-firewall", "status"], capture_output=True, text=True, check=False).stdout
    if not status.startswith("Status: enabled/running"):
        out.append("firewall-not-running")
    return out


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
    accounted, dev_ok, dev_new = set(), set(), {}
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
        elif item.startswith("dev:"):
            dev_path, gid = DEV.fullmatch(item).groups()
            slots = {k: v.split(",") for k, v in cfg.items() if re.fullmatch(r"dev\d+", k)}
            held = [k for k, v in slots.items() if v[0].removeprefix("path=") == dev_path]
            dev_ok |= {k for k in held if gid is None or f"gid={gid}" in slots[k][1:]}
            if not dev_ok & set(held):
                if held:
                    refuse(f"{name}: {held[0]} passes {dev_path} with another gid")
                slot = next((f"dev{i}" for i in range(DEV_SLOTS) if f"dev{i}" not in slots and f"dev{i}" not in dev_new), None)
                if slot is None:
                    refuse(f"{name}: no free dev slot for {item}")
                dev_new[slot] = dev_path + (f",gid={gid}" if gid else "")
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
    extra += [k for k in cfg if re.fullmatch(r"dev\d+", k) and k not in dev_tun and k not in dev_ok]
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
    dev_new = {}

fw_file = fw_net0 = None
if contained:
    try:
        expected = guest_firewall.render(site, name)
    except SystemExit as e:
        refuse(str(e.code))
    net0 = cfg.get("net0", "")
    if not net0:
        refuse(f"{name}: a contained guest has net0")
    extra += [f"nic:{k}" for k in sorted(cfg) if re.fullmatch(r"net\d+", k) and k != "net0"]
    switch = switch_problems()
    if read(f"{FW_DIR}/{vmid}.fw") != expected:
        fw_file = expected
        missing.append("firewall-file")
    if "firewall=1" not in net0.split(","):
        fw_net0 = ",".join([p for p in net0.split(",") if not p.startswith("firewall=")] + ["firewall=1"])
        missing.append("firewall-flag")
    if check:
        missing += switch
    elif switch:
        refuse(f"{name} is contained, but this node would not filter it ({', '.join(switch)}): the runbook's datacenter switch")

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
for slot, dev in dev_new.items():
    subprocess.run(["pct", "set", str(vmid), f"--{slot}", dev], check=True)
if fw_file is not None:
    # Before the flag: a NIC with firewall=1 and no file would be filtered by nothing but the defaults.
    tmp = f"{FW_DIR}/{vmid}.fw.tmp.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            f.write(fw_file)
        os.replace(tmp, f"{FW_DIR}/{vmid}.fw")
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
if fw_net0 is not None:
    subprocess.run(["pct" if kind == "lxc" else "qm", "set", str(vmid), "--net0", fw_net0], check=True)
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
