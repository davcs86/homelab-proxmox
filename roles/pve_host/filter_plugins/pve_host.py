"""pvesh options from the site file: the arguments of a create or set, and what differs from the current definition."""
import re
import shlex

LISTS = {"content", "vmid", "prune-backups"}  # order-free comma lists; the API may return prune-backups as a mapping


def _value(v):
    return ("1" if v else "0") if isinstance(v, bool) else str(v)


def _norm(key, v):
    if isinstance(v, dict):
        return ",".join(sorted(f"{k}={_value(x)}" for k, x in v.items()))
    if key in LISTS:
        return ",".join(sorted(p.strip() for p in _value(v).split(",") if p.strip()))
    return _value(v)


def pve_host_args(options):
    return " ".join(f"--{k} {shlex.quote(_value(v))}" for k, v in options.items())


def pve_host_changes(wanted, current, id_key):
    have = next((c for c in current if str(c.get(id_key)) == str(wanted[id_key])), {})
    return {k: v for k, v in wanted.items()
            if k not in (id_key, "type") and (k not in have or _norm(k, v) != _norm(k, have[k]))}


def pve_host_grant_findings(permissions, storages, zone, allowed):
    """Each granted path outside /vms, /storage/<storages> and /sdn/zones/<zone> (children included), and each privilege
    outside allowed: what pvesh get /access/permissions reports that the token must not hold. Without VM.Allocate on /vms
    the output is not what the grants make, so that is a finding too."""
    if not isinstance(permissions, dict):
        return [f"not a mapping of path to privileges: {type(permissions).__name__}"]
    roots = ["/vms"] + [f"/storage/{s}" for s in storages] + [f"/sdn/zones/{zone}"]
    out = [] if "VM.Allocate" in (permissions.get("/vms") or {}) else ["/vms: VM.Allocate missing"]
    for path, privs in sorted(permissions.items()):
        if not privs:
            continue
        if not any(path == r or path.startswith(r + "/") for r in roots):
            out.append(f"{path} ({', '.join(sorted(privs))})")
        out += [f"{path}: {p}" for p in sorted(privs) if p not in allowed]
    return out


def pve_host_floor_ancestors(floor):
    """The directories above the floor's entries that are not floor entries themselves (names under /, in order)."""
    out = []
    for entry in floor:
        parts = str(entry).split("/")
        out += [a for a in ("/".join(parts[:i]) for i in range(1, len(parts))) if a not in floor and a not in out]
    return out


def pve_host_host_path_findings(site, host_path_pattern, bind_pattern):
    """data_roots each a host path; a dir storage's path and a bind mount's host path one of them or under it; an nfs
    storage's path its /mnt/pve/<id>. The same rules as compat-check, for a site value set through the inventory."""
    roots = [str(r) for r in site.get("data_roots") or []]
    out = [f"data_roots: {r!r} is not an absolute normalised directory above the path floor"
           for r in roots if not re.fullmatch(host_path_pattern, r)]
    roots = [r for r in roots if re.fullmatch(host_path_pattern, r)]

    def outside(path):
        return not any(path == r or path.startswith(r + "/") for r in roots)

    for s in site.get("storage") or []:
        sid, path = str(s.get("storage")), s.get("path")
        if path is None:
            continue
        if s.get("type") == "dir" and not re.fullmatch(host_path_pattern, str(path)):
            out.append(f"storage {sid}: path {str(path)!r} is not an absolute normalised directory above the path floor")
        elif s.get("type") == "dir" and outside(str(path)):
            out.append(f"storage {sid}: path {str(path)!r} is not under one of data_roots")
        if s.get("type") == "nfs" and str(path) != f"/mnt/pve/{sid}":
            out.append(f"storage {sid}: path {str(path)!r} is not /mnt/pve/{sid}")
    for g in site.get("guests") or []:
        for item in map(str, g.get("root_only") or []):
            if not item.startswith("bind:"):
                continue
            if not re.fullmatch(bind_pattern, item):
                out.append(f"guest {g.get('name')}: {item!r} is not a bind of absolute normalised paths above the path floor")
            elif outside(item.split(":")[1]):
                out.append(f"guest {g.get('name')}: bind host path {item.split(':')[1]!r} is not under one of data_roots")
    return out


def pve_host_guest_heartbeats(site):
    """The guests the host pushes a heartbeat for: those that name an endpoint and are not set down. A guest that is
    probed or contained carries both flags after the agent's (pve-heartbeat)."""
    def flags(g):
        extra = (g.get("heartbeat_probe") is True, g.get("contained") is True)
        return "".join(f":{int(x)}" for x in extra) if any(extra) else ""

    return [{"name": g["name"], "key": f"gatus_heartbeat_guest_{g['name'].replace('-', '_')}_token",
             "entry": f"{g['name']}:{g['kind']}:{g['vmid']}:{g['heartbeat_endpoint']}:"
                      f"{1 if g['kind'] == 'vm' and (g.get('options') or {}).get('agent') else 0}{flags(g)}"}
            for g in site.get("guests") or [] if "heartbeat_endpoint" in g and g.get("state") != "down"]


class FilterModule:
    def filters(self):
        return {"pve_host_args": pve_host_args, "pve_host_changes": pve_host_changes,
                "pve_host_grant_findings": pve_host_grant_findings, "pve_host_host_path_findings": pve_host_host_path_findings,
                "pve_host_floor_ancestors": pve_host_floor_ancestors,
                "pve_host_guest_heartbeats": pve_host_guest_heartbeats}
