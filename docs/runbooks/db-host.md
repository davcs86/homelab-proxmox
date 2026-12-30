# Database host (`tag:db`)

One Debian 13 LXC (`db`) runs PostgreSQL 18 with TimescaleDB (Apache build), pgvector, PgBouncer and pgBackRest for every workload.
`playbooks/db.yml` (role `db_host`) configures it; the container itself is a guest of the Proxmox site
(`proxmox-nodes.md` § Guests). Paths below are the instance's (the config repository's) unless they say otherwise.

| Port | Service | Reached by |
|---|---|---|
| 5432 | PostgreSQL, TLS only | services that need `LISTEN/NOTIFY` or advisory locks, and migrators |
| 6432 | PgBouncer, transaction mode, TLS | every other service of a workload |
| 8432 | pgBackRest TLS server | the edge, which pulls backups (`tag:edge`) |
| 22 | sshd | `tag:ci` as `deploy` (this playbook), admins as their admin user (`admin_user`, `ops_admin` in the example) |

Per workload (`db_workloads` in `inventory/group_vars/all/main.yml`; the example's): database `app-<env>`, owner role `app_<env>`, a
`CONNECT` grant for that role and `admin` only, a `hostssl` line for that workload's tailnet IP, a PgBouncer pool named after the database.
Its database gets the extensions of its `extensions` list (`[vector, pg_trgm]`; without the key, `[timescaledb]`); removing a name
drops nothing.

| Role | Can do | Reaches the host from | Connections | SOPS key |
|---|---|---|---|---|
| `app_production`, `app_staging` | own their database (schemas, hypertables, data) | that workload's tailnet IP (TLS), loopback for PgBouncer | 30 each | `db_role_app_<env>_password` |
| `admin` | read only: `pg_monitor`, `pg_read_all_data` | devices in `db_admin_tailnet_hosts` (empty), loopback | 3 | `db_role_admin_password` |
| `superadmin` | everything (PostgreSQL superuser), for manual work | devices in `db_superadmin_tailnet_hosts` (`laptop`) over TLS, loopback; never PgBouncer | 3 | `db_role_superadmin_password` |
| `postgres` (OS user) | superuser over the local socket | `ssh ops_admin@db…`, then `sudo -u postgres psql` (key only, passwordless sudo) | n/a | none (peer authentication) |

## Manual access

From `laptop` (it must be on the tailnet under that name and owned by your admin user, and the **guest** workflow must have run for the database host while
it was online, because that run writes its `hostssl` line):

```sh
export SOPS_AGE_SSH_PRIVATE_KEY_FILE=~/keys/sops_admin
PGPASSWORD="$(sops decrypt --extract '["db_role_superadmin_password"]' secrets/home.sops.yaml)" \
  psql "host=db.ts.example.com user=superadmin dbname=postgres sslmode=require"
```

`sslmode=verify-full` with `sslrootcert=<file holding db_tls_ca_crt>` also verifies the server (the certificate's name is `db.ts.example.com`).
Use `superadmin` for repairs, restores and `ALTER` work; use the owner roles through the app, and `admin` for looking around. Without the
laptop on the tailnet: `ssh ops_admin@db.ts.example.com` (your key from `admin_ssh_public_keys`), then `sudo -u postgres psql`. If a connection is refused with "no pg_hba.conf entry",
the device was not visible during the last run: confirm it with **node-admin → list-devices** and run **guest** again.

Add a device to `db_superadmin_tailnet_hosts` (or `db_admin_tailnet_hosts`) in `inventory/group_vars/all/main.yml`, merge, run **guest**. Remove it the same way; the next run
rewrites `pg_hba.conf` whole. Passwords never go on a command line: read them from SOPS as above.

## First build

1. **Secrets.** Run **Actions → init-secrets** with `fill_missing` on the branch. It adds the four `db_role_*_password` values (`admin`, `superadmin`, one per workload), the
   database TLS CA and server cert (`db_tls_*`, its own CA, not the pgBackRest one), and, signed by the pgBackRest CA, the
   database host's pgBackRest server cert and the edge's client cert (`pgbackrest_db_server_*`, `pgbackrest_edge_client_*`).
   Nothing existing changes. A set that is only partly present is refused.
2. **Edge.** Run **deploy** (tailnet). The edge now holds its client cert and the `[main]` stanza section; the backup timers stay
   off (`pgbackrest_backups_enabled: false`).
3. **Container.** The `db` guest of the site file (`nodes/<site>.yml`): an existing container is adopted, a new one is added with
   **add-guest**, both as `proxmox-nodes.md` § Guests says. Its shape: `kind: lxc`, a Debian 13 `template`, `cores: 2`,
   `memory: 3072`, `options.swap: 0`, no `nesting`, `root_only: [tun]`, and two `disks`: the root (`storage: <a zfspool
   storage>`, `size: 8`) and the data volume (`storage: <a zfspool storage>`, `size: 64`, `path: /var/lib/postgresql`). The
   data volume is a separate filesystem, so the heartbeat's 85% check measures the data and not the root disk.
   **Its ZFS tuning** (`recordsize=16K`, `compression=lz4`, `atime=off`) is by hand on the PVE host; no job sets it. Find
   the data volume's dataset from its volume ID: in `pct config <vmid>`, the `mp` line with `mp=/var/lib/postgresql`;
   the volume ID is the first comma-separated field of its value (for example `local-zfs:subvol-<vmid>-disk-1`):
   ```sh
   zfs list -H -o name "$(pvesm path <volume id>)"
   ```
   (`pvesm path` prints the subvolume's mountpoint, and `zfs list` names the dataset mounted there.) The name it prints
   must end in `subvol-<vmid>-disk-N`; anything else (for example `rpool/data`, when the subvolume is not mounted) means
   stop, and run no `zfs set`. Never run the `zfs set` below on the storage's pool or parent dataset (for example
   `rpool/data`): every guest's new data would take it. A volume on a `dir` storage has no dataset of its own: there is
   nothing to tune.
   - **An adopted db:** the properties were set when the container was made; check them with
     `zfs get recordsize,compression,atime <dataset>`. If it shows other values, leave them, or set them knowing they
     affect only new writes.
   - **A new db from add-guest:** as soon as add-guest's apply job has created the volume,
     `zfs set recordsize=16K compression=lz4 atime=off <dataset>`. `recordsize` and `compression` apply only to what is
     written afterwards: files the first **guest** converge wrote before keep the old values until they are rewritten.
4. **Host key**, under the alias `db`. A db guest added with **add-guest** has it read at first contact (the apply job's
   `host_key` output) and pinned into `inventory/known_hosts_guests` by **node-admin → pin-host-key**, within that run. An
   adopted db guest with no `db` line in `known_hosts` or `known_hosts_guests` has it in **proxmox-apply**'s summary: pin it
   with **node-admin → pin-host-key** (`host: db`, `public_key`: that key), as `proxmox-nodes.md` § Guests says. Either way
   the db's `ansible_ssh_common_args` read both files (`-o "UserKnownHostsFile={{ inventory_dir }}/known_hosts
   {{ inventory_dir }}/known_hosts_guests"`). Only for a container made by hand outside the site file, on the PVE host:
   `pct exec <id> -- cat /etc/ssh/ssh_host_ed25519_key.pub`, compare its fingerprint with
   `pct exec <id> -- ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`, then add the line `db <that key>` to `known_hosts` in a PR.
5. **Bootstrap**, only for a db container made by hand outside the site file. Skip it for a db guest added with **add-guest**:
   its first contact (`scripts/first-contact.sh`) has created the deploy user (`deploy_user`) with the deploy key and the
   admin keys (`admin_ssh_public_keys`), and joined the tailnet as `db_tailnet_hostname` with a key minted for the inventory's
   `tailnet_host_tag`; the admin user arrives with the first **guest** converge, through `tailnet_host`. Skip it for an
   adopted db guest too, which is bootstrapped already. Both go straight to step 6.
   For a container made by hand (once, from an admin machine that has the SOPS key and the SSH key you gave the container for
   root; over the LAN): mint a one-hour key with `--tags tag:db` (the platform's `docs/runbooks/tailnet-devices.md`), then
   from the config repository's checkout with this repository as `home/` and the platform at its pinned commit as `platform/`
   inside it (the layout the **guest** workflow uses):
   ```sh
   export DB_TAILSCALE_AUTHKEY=<the key>
   cd platform && export PLATFORM_INSTANCE_DIR=.. && . scripts/instance.sh
   ANSIBLE_ROLES_PATH=roles:../home/roles ansible-playbook ../home/playbooks/db.yml \
     -e @playbooks/group_vars/all/versions.yml -e @playbooks/group_vars/all/instance.yml \
     -e db_stage=bootstrap -e ansible_user=root -e ansible_host=<LAN IP of the container>
   ```
   It creates the `deploy` user and your admin user (`admin_user`, keys from `admin_ssh_public_keys`), hardens sshd, installs the pinned Tailscale and joins as `db_tailnet_hostname` with the db host's `tailnet_host_tag` in `inventory/hosts.yml` (`tag:db`). Check
   **node-admin → list-devices**: `db` carries `tag:db`.
6. **Converge.** **node-admin → mint-ci-key** (24 h), then, in the config repository, **Actions → guest** with the database host's name and mode `check`
   (`--check`: changes nothing, lists what would change), then with mode `converge`. It installs the pinned packages, writes the
   configuration, creates roles, databases and their extensions, sets passwords, builds the PgBouncer user list from
   PostgreSQL's SCRAM verifiers, and ends with checks: all four listeners answer, `ssl=on`, `max_locks_per_transaction=1024`,
   UTF8, no `pg_hba` errors, TimescaleDB's version equals `db_timescaledb_version` where a database has it, and a pooled query succeeds as each workload role.
   A workload host that is not on the tailnet yet gets no `hostssl` line and a message; run again after it joins. Archiving is turned on
   only when the stanza exists (step 7); the same message says what to run.
7. **Backups.** The first **guest** run finds no stanza on the edge, leaves `archive_mode` off and says so. On the edge, once
   (PostgreSQL must be running): `sudo -u pgbackrest pgbackrest --stanza=main stanza-create`. Run **guest** again: it sees the stanza,
   turns archiving on (one PostgreSQL restart) and ends with `pgbackrest --stanza=main check`. The edge's timers (Sundays a full, Monday to
   Saturday a differential, `pgbackrest_full_schedule` and `pgbackrest_diff_schedule`) are enabled by **deploy** and skip silently until the stanza exists. Take the first
   full by hand (`sudo -u pgbackrest pgbackrest --stanza=main --type=full backup`) and read the repository size against the 15 GB budget.
   After every successful backup the edge pushes to the Gatus endpoint `edge_pgbackrest-backup` (`/usr/local/sbin/pgbackrest-heartbeat`, token
   `gatus_heartbeat_pgbackrest_token`); Gatus alerts through ntfy when 26 h pass without one. It alerts from the first deploy until the first
   backup has run, which is expected, like the other heartbeats before their hosts exist.
8. **Heartbeat.** **guest** writes and enables `db-heartbeat.timer` (`roles/db_host/tasks/heartbeat.yml`, the same files
   `pve-setup.py db-heartbeat` installed before). Set in the inventory `db_heartbeat_endpoint` (the Gatus key of the `db-heartbeat`
   monitor, `<group>_<name>`), `db_heartbeat_seconds` and, while the container cannot resolve the status host through DNS,
   `db_heartbeat_edge_ip` (the edge's tailnet IPv4); the token is `gatus_heartbeat_db_token`. The checks connect to
   `db_heartbeat_check_host`, by default the container's **tailnet IP** (`tailscale ip -4` inside it): PostgreSQL and PgBouncer
   listen on loopback and that address, pgBackRest only on that address, so only it works for all three checks. The data
   directory checked is `db_data_dir`.
9. **Gate before cutover** (build guide, phase 3): restore a staging dump into a scratch database, compare row counts, one full restore
   and one point-in-time recovery from the edge repository, both timed.

## Sizing

The container has 3 GiB, 2 cores and no swap. Where each number lives and why (the arithmetic is in the platform's `docs/decisions.md`):

| Setting | Value | Where |
|---|---|---|
| `max_connections` | 90 | `roles/db_host/defaults/main.yml` (`db_pg_settings`) |
| Role connection limits | 40 per workload, 3 `admin`, 3 `superadmin` | `db_workloads`, `db_admin_connection_limit`, `db_superadmin_connection_limit` |
| PgBouncer pool | 20 per database (server connections); `max_client_conn` 200 | `db_pgbouncer_pool_size`; `templates/pgbouncer.ini.j2` |
| `shared_buffers`, `work_mem`, `maintenance_work_mem`, `autovacuum_work_mem` | 768MB, 8MB, 256MB, 64MB | `db_pg_settings` |

The playbook refuses to run when the role limits plus 3 reserved slots exceed `max_connections`. Change the container size and these together.
Memory use is an estimate until measured: after the first restore read the container's memory with `pct exec <id> -- free -m`, check the
journal of the PVE host for OOM kills, and tune from there.

## Why it can be re-run

Every task is idempotent. A role password is set only when logging in with the SOPS value fails, so a rotated secret converges and a
steady state changes nothing. `pg_hba.conf` is rewritten whole from the template; a workload is added by adding it to `db_workloads`
(with a `password_key` that you also add to `CORE_GENERATED` in the platform's `scripts/init_secrets.py` and to
`CORE_GENERATED_KEYS` in its `scripts/core_secret_keys.py`, then `fill_missing`); see its `docs/runbooks/onboard-service.md`.

## Constraints worth knowing

- **Compression is not enabled.** The package is TimescaleDB's Apache build; compression needs the community build.
- **The extension version must equal the source's for a restore.** Pin the version the restore source runs. Read
  `SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'` again before the cutover and after any bump of either side.
- **Locale is `C.UTF-8`** (`db_cluster_locale`, `db_workload_locale`), the owner's choice. The workload databases are created with
  `db_workload_locale`, so drop and recreate an empty one to change it. A dump restored from another server keeps its data; compare
  `SELECT datcollate FROM pg_database` there once, because text ordering in indexes follows the collation.
- **Role settings** are per workload `settings:` (today `idle_in_transaction_session_timeout: 10min`); any key PostgreSQL accepts in `ALTER ROLE … SET`
  works, and a changed value applies to new sessions.
- **`tag:ci` reaches this host's sshd and the `deploy` user has passwordless sudo.** Anything that runs with a `tag:ci` key (including
  an app's deploy pipeline) can become root here. Accepted; `tag:deploy` would narrow it with a one-line grant change plus the workflow's key.
- `tailscale up` runs with `--accept-dns=true` (the host resolves `edge.ts…` and the workload names through MagicDNS). If apt cannot resolve
  names after the join, look at headscale's DNS settings first.

## Upgrading a pin

Edit the pin and its reason in `playbooks/group_vars/all/pins.yml` here; once a release carries it and the config repository's
callers pin that release, run **guest**. The packages are held, so
nothing changes until you do. That run does not refresh the package lists, so a pin newer than them stops it with "no available
installation candidate"; first run **guest** for the database host in mode `update` (refreshes them, upgrades what is not pinned).
If a run fails after the package step, TimescaleDB's scheduled jobs fail until a run ends green, so run it again.
A TimescaleDB bump also updates the extension in each database that has it
(`ALTER EXTENSION timescaledb UPDATE`, not undone in place); the old version's package stays installed and held, because a restore
to a point before the update needs its library. The PostgreSQL major, the TimescaleDB version (must match the restore source) and pgBackRest (must equal the
edge's upstream version, the platform's `pgbackrest_package_version`) move together; a PostgreSQL major upgrade is a new cluster, not a pin bump.

## Decided, and what is still open

Settled: locale `C.UTF-8`; backups on `pgbackrest_*_schedule` (weekly full, daily differential); archiving that follows the stanza; an edge
heartbeat after each backup; `idle_in_transaction_session_timeout = 10min` on both owner roles and no `statement_timeout` (the migrator shares the
owner role); the read-only `admin` has no remote device (`laptop` has `superadmin`, and the edge holds no
database credentials).

| Still open | Where | Now |
|---|---|---|
| Compression (community build, per-hypertable policy) | not implemented | none |
| A remote device for the read-only `admin`, if you ever want one | `db_admin_tailnet_hosts` | `[]` |
| Per-role `statement_timeout`, once you have measured the longest legitimate query | `settings:` of each entry in `db_workloads` | unset |

## Break glass

`pct enter <id>` on the PVE host reaches the container without the tailnet. `pg_hba.conf` accepts only the tailnet IPs listed and
loopback, so a lost workload address is fixed by the next **guest** run. To restore PostgreSQL from the edge repository, run `pgbackrest --stanza=main restore` on the database host after
`systemctl stop postgresql@18-main`, also when it looks down: a server that failed is started again. The platform's `docs/runbooks/recovery.md` covers the edge, not this host.
