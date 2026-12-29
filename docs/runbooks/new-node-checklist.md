# A new node: the checklist

The order to follow when another Proxmox host joins an instance, what to read on the host first, and what the first
onboarding (December 2026) got wrong. The commands are in `proxmox-nodes.md`, section "A new node" (steps 1 to 7); this
page does not repeat them. `<site>` is the new site's name (`nodes/<site>.yml`), `<host>` its tailnet name; other values
are the example instance's.

## Rules that hold for every node

- **Root access on a Proxmox host is never changed by Terraform, Ansible or an agent:** sshd's configuration, `/root`,
  `root@pam`, `/etc/pve/firewall/`, `/etc/network/interfaces`. Hardening is the owner's, by hand.
- **Decide the owner's break-glass access before step 6 of `proxmox-nodes.md`.** "SSH: keys only" sets
  `PasswordAuthentication no`. An owner who keeps password-based root login on the LAN as break-glass access skips that
  part, and decides per node whether the host gets a firewall (`cluster.fw`).
- **Every change reaches a host through a merged PR and a registered workflow, or an owner step.** An agent reads a
  host; it does not change one.
- **No secret in a repository, a log or a commit.** New secrets go into the new environment only; list what exists
  first (`gh secret list --env <environment>`) and overwrite nothing.

## Before the PR: read the host

| Value | Command on the host | Site-file key |
|---|---|---|
| Proxmox node name | `hostname` (also `ls /etc/pve/nodes`) | `node`, when it differs from `<host>` |
| ZFS ARC cap, in MiB | `cat /sys/module/zfs/parameters/zfs_arc_max`, divided by 1048576 | `arc_max_mib` (never a guess; `0` means no cap is set: decide one first) |
| Swap | `swapon --show` | `zram_swap_mib`, when the host has no swap device |
| Pools and disks | `zpool list`, `lsblk -d` | `heartbeat.pools`, `heartbeat.smart_devices` |
| Storages | `pvesm status`, `/etc/pve/storage.cfg` | `storage` (not `local`) and `data_roots` |
| Backup jobs | `pvesh get /cluster/backup` | `backup_jobs` |
| Guests | `pct list`, `qm list`, then `pct config <vmid>` / `qm config <vmid>` | `guests`, each `adopted: true` with its `options` and `root_only` as they are |
| Host key | `awk '{print "<host>", $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub` | `inventory/known_hosts` |

## Order

1. **Owner: keys and the environment** (step 1): environment `proxmox-<site>` with `NODE_SSH_KEY` and
   `SOPS_AGE_SSH_PRIVATE_KEY`.
2. **Owner: on the host** (step 2): the `homelab` user, the kernel pin, Tailscale at the platform's pin, held. No
   tailnet join yet.
3. **The config PR** (step 3). A site is named in these places of the config repository, all in one PR:
   - `nodes/<site>.yml`;
   - `inventory/hosts.yml`: the host under `proxmox_hosts`;
   - `inventory/known_hosts`: the host key line;
   - `.sops.yaml`: the two `secrets/nodes/<site>/` rules, before the default rule;
   - `policy/policy.hujson`: `tag:<site>` and `tag:ci-<site>`, the three grants and their tests;
   - the two `edge_monitors` entries (the `tcp://…:8006` probe and the heartbeat) and the heartbeat's interval;
   - **the callers:** none to change where the config repository's `proxmox-host`, `proxmox-plan`, `proxmox-apply`,
     `proxmox-upgrade` and `guest` callers take the site as typed text; a caller that offers it as a `choice` gains it.
4. **Owner, after the merge** (step 4): **init-secrets** with `fill_missing`; **deploy**; the tailnet join with
   `tag:<site>` and **node-admin → approve-device**; **node-admin → mint-key** for the 90-day `tag:ci-<site>` key.
5. **A second, small PR: the probe's address.** Gatus's plain `tcp://` check resolves with the system resolver, not the
   tailnet's, so a MagicDNS name never connects and the monitor stays red on a healthy host. Once the host has joined,
   read its tailnet IPv4 (`tailscale ip -4` on the host), keep it in a variable of the instance and point the probe at
   it. It takes effect at the next **deploy**.
6. **Preflight** (step 5): `ssh … homelab@<host> sudo -n true` prints `ok`.
7. **Owner: hardening** (step 6), within the rules above.
8. **The host passes** (step 7): **proxmox-host** with `mode: check`, then `converge`, then `converge` again: the second
   reports `changed=0`, and each run ends with `root access unchanged`.
9. **Adopt the existing guests:** **proxmox-apply** without `plan_sha256`. The plan must read `N to import, 0 to add,
   0 to change, 0 to destroy`; any other line means the site file does not describe a guest as it is: fix the file,
   never apply. Then **proxmox-apply** with the plan's SHA-256; then **proxmox-plan** prints `No changes`.
10. **Configured guests:** **guest** with each guest's name and `mode: check`, then `converge`, then `converge`
    again (`changed=0`). Guests on the shared secrets run with the 24-hour `tag:ci` key: when a run fails with
    `authkey expired`, run **node-admin → mint-ci-key** first.

## Adding guests afterwards

One PR holds the guest's site-file entry, its inventory entry and its tag with grants; merge; **deploy**; then
**add-guest**:

- **add-guest is two runs a guest.** Without `plan_sha256`: the join key, the images and a plan (`1 to add`). With the
  SHA-256 that run prints: the create, first contact, the host-key pin and the plays.
- **One guest at a time, and never two runs at once.** Each run commits to `main`; a second run started seconds later
  loses the push (`this run's commit conflicts with what is on main now`) and is run again.
- **Merge nothing to `main` between a guest's plan run and its create run.** A plan is admitted at one commit; after any
  merge the create refuses (`admitted at another commit … plan again`).
- **A create that failed after Terraform made the guest is resumed with the same two runs:** the plan run then prints
  `No changes` and still gives a SHA-256; the run with it goes on to first contact.
- **A guest deleted by hand while still in Terraform's state** is planned as `1 to add` by the next plan run.
- **Removing one:** `retired: true` or, for a guest with `state`, `state: down`, then **proxmox-apply**, twice; then
  **node-admin → remove-device** for its tailnet node, and for a retired guest the guest and
  `/var/lib/homelab/first-contact/<guest>.<vmid>.done` deleted by hand; a later PR removes the entries.

## What went wrong the first time

| Symptom | Cause | Fixed in |
|---|---|---|
| **proxmox-apply**: `<guest> (vmid …) runs on no host of the site (<node>)` | the node's own name was not its tailnet name | v0.2.6 (`node:` in the site file) |
| A new container has no network (`Temporary failure resolving`) | created with `ostype: unmanaged`, the provider's default | v0.2.7 |
| A new VM: `the guest did not answer within 10 minutes` | first contact waited with `qm guest ping`, which is no command of `qm` | v0.2.8 |
| **node-admin → remove-device** ends red after removing the device | the platform's play could not write an empty list of paths | `homelab-platform` after v0.4.0 |
| The host's `tcp://…:8006` monitor stays red on a healthy host | the probe used a MagicDNS name | step 5 above |
| PostgreSQL killed for memory in a small container | `shared_buffers` sized for a larger guest, and no swap on the host | the instance's `db_pg_settings`; `zram_swap_mib` |
