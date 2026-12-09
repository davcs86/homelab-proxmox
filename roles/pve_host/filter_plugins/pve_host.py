"""pvesh options from the site file: the arguments of a create or set, and what differs from the current definition."""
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
    outside allowed: what pvesh get /access/permissions reports that the token must not hold."""
    roots = ["/vms"] + [f"/storage/{s}" for s in storages] + [f"/sdn/zones/{zone}"]
    out = []
    for path, privs in sorted((permissions or {}).items()):
        if not privs:
            continue
        if not any(path == r or path.startswith(r + "/") for r in roots):
            out.append(f"{path} ({', '.join(sorted(privs))})")
        out += [f"{path}: {p}" for p in sorted(privs) if p not in allowed]
    return out


class FilterModule:
    def filters(self):
        return {"pve_host_args": pve_host_args, "pve_host_changes": pve_host_changes,
                "pve_host_grant_findings": pve_host_grant_findings}
