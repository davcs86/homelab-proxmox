#!/usr/bin/env python3
"""guest-firewall.py <site-file.json|yml> <guest>: prints the Proxmox firewall file (/etc/pve/firewall/<vmid>.fw) of a
`contained` guest, from the site file alone. root-only.sh installs it with firewall=1 on the guest's one NIC.

An allowlist: the guest sends only from its own address (ipfilter-net0), reaches the resolver, every other contained
guest of the site and each guest its lan_peers names on udp/41641 (a direct tailnet path, not a relay), and public IPv4
addresses on tcp/80, tcp/443, udp/123 and udp/3478. Every other packet, in or out, IPv4 or IPv6, meets a DROP rule
before the policy. Exit 1, printing nothing, for a guest that is not contained or a site file that does not hold what the
file needs."""
import ipaddress
import json
import sys
from pathlib import Path

# Not public: this network, private, CGNAT (the tailnet), loopback, link-local, multicast and reserved.
NONPUBLIC = ["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
             "224.0.0.0/3"]
OPTIONS = [("enable", "1"), ("policy_in", "DROP"), ("policy_out", "DROP"), ("macfilter", "1"), ("ipfilter", "1"),
           ("ndp", "0"), ("radv", "0"), ("dhcp", "1"), ("layer2_protocols", "IPv4,ARP")]
TAILNET_PORT = 41641


def refuse(why):
    sys.exit(f"guest-firewall: {why}; nothing is printed")


def address(value, what):
    try:
        return str(ipaddress.IPv4Address(value))
    except (ipaddress.AddressValueError, TypeError):
        refuse(f"{what} is not an IPv4 address")


def render(site, name):
    guests = [g for g in site.get("guests") or [] if isinstance(g, dict)]
    guest = next((g for g in guests if g.get("name") == name), None)
    if guest is None:
        refuse(f"{name} is not a guest of the site")
    if guest.get("contained") is not True:
        refuse(f"{name} is not contained")
    lan = site.get("lan")
    if not isinstance(lan, dict):
        refuse("the site has no lan")
    own, dns = address(guest.get("lan_address"), f"{name}'s lan_address"), address(lan.get("dns"), "lan.dns")
    others = [g for g in guests if g.get("contained") is True and g.get("name") != name]
    named = guest.get("lan_peers", [])
    if not isinstance(named, list):
        refuse(f"{name}'s lan_peers is not a list")
    for peer in named:
        found = next((g for g in guests if g.get("name") == peer), None)
        if found is None or found.get("contained") is True:
            refuse(f"{name}'s lan_peers names {peer}, which is not a guest of the site that is not contained")
        others.append(found)
    peers = sorted(address(g.get("lan_address"), f"{g.get('name')}'s lan_address") for g in others if g.get("state") != "down")
    out = ["# Written by homelab-proxmox (root-only.sh) from the site file; edit the site file, never this file.",
           "[OPTIONS]", ""]
    out += [f"{k}: {v}" for k, v in OPTIONS]
    out += ["", "[IPSET ipfilter-net0]", "", own, "", "[IPSET nonpublic]", ""] + NONPUBLIC + ["", "[RULES]", ""]
    out += [f"OUT ACCEPT -source {own} -dest {dns} -p udp -dport 53", f"OUT ACCEPT -source {own} -dest {dns} -p tcp -dport 53"]
    out += [f"OUT ACCEPT -source {own} -dest {p} -p udp -dport {TAILNET_PORT}" for p in peers]
    out += ["OUT DROP -dest +guest/nonpublic",
            f"OUT ACCEPT -source {own} -p tcp -dport 80,443", f"OUT ACCEPT -source {own} -p udp -dport 123,3478",
            "OUT DROP"]
    out += [f"IN ACCEPT -source {p} -dest {own} -p udp -dport {TAILNET_PORT}" for p in peers]
    out += ["IN DROP"]
    return "\n".join(out) + "\n"


def load(path):
    text = Path(path).read_text()
    if path.endswith(".json"):
        return json.loads(text)
    import yaml
    return yaml.safe_load(text)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: guest-firewall.py <site-file.json|yml> <guest>")
    try:
        doc = load(sys.argv[1])
    except Exception as e:  # noqa: BLE001  fail closed on any unreadable input
        refuse(f"the site file is unreadable ({type(e).__name__})")
    sys.stdout.write(render(doc if isinstance(doc, dict) else {}, sys.argv[2]))
