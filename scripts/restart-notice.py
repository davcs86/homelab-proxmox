#!/usr/bin/env python3
"""restart-notice.py <plan.json>: the guests a plan (`terraform show -json`) updates in place, each with the attributes it
changes, marked `restarts` where the provider restarts the guest, if running, to apply them. Markdown on stdout for the plan
summary; nothing when no guest is updated. Prints attribute names only, never values; exits 0 whatever the plan holds."""
import json
import sys

# Mirrors containerUpdate and vmUpdate of bpg/proxmox PROVIDER_VERSION (proxmoxtf/resource/{container,vm}): re-read both on
# every provider bump; restart-notice-test.py fails until this version equals the pin.
PROVIDER_VERSION = "0.123.1"
LXC = "proxmox_virtual_environment_container"
VM = "proxmox_virtual_environment_vm"
LXC_RESTARTS = {"console", "device_passthrough", "environment_variables", "idmap", "initialization", "memory", "mount_point",
                "network_interface", "operating_system", "unprivileged"}
VM_RESTARTS = {"acpi", "amd_sev", "audio_device", "bios", "boot_order", "efi_disk", "hostpci", "initialization",
               "keyboard_layout", "kvm_arguments", "machine", "numa", "operating_system", "rng", "scsi_hardware", "serial_device",
               "tablet_device", "tpm_state", "usb", "vga", "virtiofs", "watchdog"}
PVE_HOTPLUG_DEFAULT = "network,disk,usb"


def first(value):
    return value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else {}


def hotplug(after, feature):
    value = after.get("hotplug") or PVE_HOTPLUG_DEFAULT
    if value == "0":
        return False
    return value == "1" or feature in {f.strip() for f in value.split(",")}


def unknown_anywhere(value):
    if isinstance(value, dict):
        return any(unknown_anywhere(v) for v in value.values())
    if isinstance(value, list):
        return any(unknown_anywhere(v) for v in value)
    return value is True


def changed_keys(old, new, keys):
    return {k for k in keys if old.get(k) != new.get(k)}


def lxc_restarts(attr, before, after):
    if attr == "disk":
        return changed_keys(first(before.get("disk")), first(after.get("disk")), ["mount_options"]) != set()
    return attr in LXC_RESTARTS


def vm_restarts(attr, before, after):
    if attr in VM_RESTARTS:
        return True
    if attr == "agent":
        return bool(changed_keys(first(before.get("agent")), first(after.get("agent")), ["enabled", "trim", "type"]))
    if attr == "cpu":
        diff = changed_keys(first(before.get("cpu")), first(after.get("cpu")), set(first(before.get("cpu"))) | set(first(after.get("cpu"))))
        return not (diff == {"hotplugged"} and hotplug(after, "cpu"))
    if attr == "memory":
        old, new = first(before.get("memory")), first(after.get("memory"))
        sizes = [(old.get(k) or 0, new.get(k) or 0) for k in ("dedicated", "floating", "shared")]
        grow_only = all(n >= o for o, n in sizes) and any(n > o for o, n in sizes)
        return not (grow_only and not changed_keys(old, new, ["hugepages", "keep_hugepages"]) and hotplug(after, "memory"))
    if attr == "disk":
        old = {d.get("interface"): d for d in before.get("disk") or [] if isinstance(d, dict)}
        for d in after.get("disk") or []:
            o = old.get(d.get("interface")) if isinstance(d, dict) else None
            if o is None:
                continue
            if changed_keys(o, d, ["aio", "queues", "datastore_id"]) or (o.get("size") != d.get("size") and not hotplug(after, "disk")):
                return True
    return False


def notice(plan):
    lines = []
    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        if rc.get("type") not in (LXC, VM) or change.get("actions") != ["update"]:
            continue
        before, after = change.get("before") or {}, change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        attrs = sorted(k for k in set(before) | set(after) | set(unknown) if before.get(k) != after.get(k) or unknown_anywhere(unknown.get(k)))
        rule = lxc_restarts if rc["type"] == LXC else vm_restarts
        marked = any(rule(a, before, after) for a in attrs)
        kind = "lxc" if rc["type"] == LXC else "vm"
        names = ", ".join(f"`{a}`" for a in attrs)
        lines.append(f"- `{rc.get('index')}` ({kind} {after.get('vm_id', before.get('vm_id'))}): {names}"
                     + (" — **restarts** if running" if marked else ""))
    if not lines:
        return ""
    return "### Guests changed in place\n\n" + "\n".join(lines) + "\n"


def main():
    if len(sys.argv) != 2:
        print("usage: restart-notice.py <plan.json>", file=sys.stderr)
        return 0
    try:
        with open(sys.argv[1]) as f:
            text = notice(json.load(f))
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as e:
        text = f"### Guests changed in place\n\nrestart notice unavailable: {type(e).__name__}\n"
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
