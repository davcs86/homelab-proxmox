# Home-side setup

Names and values below are the example instance's (`examples/instance-home`); paths are the instance's unless they say otherwise.

| Host | Needs |
|---|---|
| backup host (`tag:backup`) | Debian 13 VM `backup` (1 core, 1 GiB). Its archive disk is a second disk (16G), formatted ext4 and mounted at `/home/edge-backup/headscale` with `nofail` over an immutable mountpoint, so a missing disk makes rsync fail instead of filling the system disk. While that disk sits on the Proxmox host's own pool, the archives share the pool's failure domain. User `edge-backup`; `authorized_keys` line printed by the deploy run: `restrict,command="rrsync -wo ~/headscale" ssh-ed25519 <public key>`; the host's ed25519 key is pinned in `backup_host_known_hosts` (`awk '{print "backup.ts.example.com", $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub` on the VM; replace it when the VM is rebuilt). The host must be a tailnet node named `backup`: each deploy writes its address into the edge's `/etc/hosts`, which cannot resolve MagicDNS. The edge's rrsync is write-only, so the VM prunes itself: `edge-backup-prune.timer` (daily 05:00 UTC, `/usr/local/sbin/edge-backup-prune`) deletes archives older than 14 days but always keeps the newest 14. Its Beszel agent (push) is installed and upgraded by hand: § Beszel agent (by hand) |
| Proxmox (`tag:<site>`, host `pve`) | Set up and run as `docs/runbooks/proxmox-nodes.md` says. `pve-heartbeat.timer`, every `interval` (60 s) of the site file's `heartbeat`, written by **proxmox-host** (`roles/pve_host/tasks/heartbeat.yml`): `success=true` only while `zpool status -x`, SMART on `smart_devices` and the capacity of `pools` (< 85%) are healthy and the root-access flag is absent, otherwise `success=false&error=<cause>` to `https://status.private.example.com/api/v1/endpoints/home_proxmox-heartbeat/external` (`endpoint`; token `gatus_heartbeat_pve_token` from `secrets/nodes/<site>/heartbeat.sops.yaml`); silence for `heartbeat_pve_interval` alerts |
| app VM (`tag:app`, hostname `app`) | Debian 13 VM, 4 cores / 8 GiB / 40G, converged by **app-host** (`deploy-compose-app.md` §1.1). Its env: `APP_URL=https://app.public.example.com` (`deploy-compose-app.md` §4.1) |
| staging app VM (`tag:app-staging`, hostname `app-staging`) | Same shape as the app VM, with its **own** database, role, encryption keys and `APP_URL=https://app-staging.public.example.com`; reaches only `tag:db` 5432/6432 and `tag:edge` 443 (its own name; Caddy denies its tailnet address on every other hostname). Served by the edge at `https://app-staging.public.example.com` (public on 443, rate limited; UI 3000, `/agent` 9000). See the platform's `docs/runbooks/onboard-service.md`. |
| DB host (`tag:db`) | Built and converged by `playbooks/db.yml` (`db-host.md`). pgBackRest **2.59.2** running its own TLS server on 8432 (the edge pulls backups) and pushing WAL with `repo1-host=edge.ts.example.com`, `repo1-host-type=tls`; client cert/key + CA from `secrets/platform.sops.yaml` (`pgbackrest_tls_client_*`, CN `db-pgbackrest`). PostgreSQL 18, data dir `/var/lib/postgresql/18/main`; the edge backs it up on `pgbackrest_full_schedule` (full) and `pgbackrest_diff_schedule` (differential), skipped until the stanza exists, and pushes `edge_pgbackrest-backup` to Gatus after each success (silence for 26 h alerts). PgBouncer listens on 6432. Heartbeat: `db-heartbeat.timer` inside the container, every `db_heartbeat_seconds` (300), written by **db-host** (`roles/db_host/tasks/heartbeat.yml`): `success=true` only while `pg_isready` answers on 5432 and 6432, 8432 accepts connections and the data directory's filesystem is under 85%, otherwise `success=false&error=<postgres pgbouncer pgbackrest disk-full disk-unreadable>` to `https://status.private.example.com/api/v1/endpoints/home_db-heartbeat/external` (`db_heartbeat_endpoint`; token `gatus_heartbeat_db_token` from `secrets/home.sops.yaml`); silence for `heartbeat_db_interval` (11 min) alerts. |

## Beszel agent (by hand)

The backup host is a push system of the platform's Beszel hub that no playbook converges. These steps install what the platform's
`beszel_agent` role installs (same paths, user, modes and unit). `<version>` and `<sha256>` are the platform's
`beszel_agent_version` and `beszel_agent_sha256` (`versions.yml`) and must equal the pin the instance runs (`compat.yml`'s
`ci_platform`); as of this writing `0.21.2` and `0359a4c3b9d800ba865b2be4081c7f0df8ba29a8c5c0ac76e72f490f28496909`. The
instance's own values: `<monitor_private_hostname>`, `<edge tailnet IPv4>` (the edge's tailnet address) and `<hub public key>`
(`beszel_hub_public_key` of the instance inventory). The hub's system `backup` exists once the platform's deploy has run with
it in `beszel_systems`. Run the steps in order; steps 2 to 5 as root (sudo) on the backup host, in a shell with `bash`.

**1. Decrypt the pair on the operator machine** and copy it into a private directory in your home on the host.
`beszel_token_backup` and `beszel_fingerprint_backup` live in `<instance>/secrets/home.sops.yaml` (a push system with no `site`
that is not the edge). Never put them on a command line, into shell history or into a world-readable file. The `umask` change
stays inside the subshell, the temporary directory is outside any repository, and the trap removes the plaintext whatever
fails. `<operator>` is your login on the host:

```sh
(
  set -e
  umask 077
  t=$(mktemp -d)
  trap 'shred -u "$t"/* 2>/dev/null; rmdir "$t" 2>/dev/null' EXIT
  sops decrypt --extract '["beszel_token_backup"]' <instance>/secrets/home.sops.yaml > "$t/token"
  sops decrypt --extract '["beszel_fingerprint_backup"]' <instance>/secrets/home.sops.yaml > "$t/fingerprint"
  ssh <operator>@backup 'install -d -m 0700 ~/beszel-in'    # tailnet name of the host
  scp "$t/token" "$t/fingerprint" <operator>@backup:beszel-in/
)
```

**2. User and directories.**

```sh
id beszel >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin --no-create-home beszel
install -d -m 0755 -o root /etc/beszel-agent /usr/local/lib/beszel-agent
install -d -m 0755 -o beszel /var/lib/beszel-agent
```

If the host runs Docker and should report containers, also `usermod -aG docker beszel` (the role does this when the group exists).

**3. Download, verify and install the pinned binary.** It stops at the first failure, in particular a checksum mismatch
installs nothing, and it removes its download directory:

```sh
(
  set -e
  v=<version>
  d=$(mktemp -d)
  trap 'rm -rf "$d"' EXIT
  cd "$d"
  curl -fsSLO "https://github.com/henrygd/beszel/releases/download/v$v/beszel-agent_linux_amd64.tar.gz"
  echo "<sha256>  beszel-agent_linux_amd64.tar.gz" | sha256sum -c -
  install -d -m 0755 -o root "/usr/local/lib/beszel-agent/$v"
  tar -xzf beszel-agent_linux_amd64.tar.gz -C "/usr/local/lib/beszel-agent/$v" --owner=root --group=root beszel-agent
  ln -sfn "/usr/local/lib/beszel-agent/$v/beszel-agent" /usr/local/bin/beszel-agent
)
```

**4. Install the secrets (0400, owner `beszel`)** from `/home/<operator>/beszel-in`, then remove it:

```sh
(
  set -e
  d=/home/<operator>/beszel-in
  install -m 0400 -o beszel "$d/token" /etc/beszel-agent/token
  install -m 0400 -o beszel "$d/fingerprint" /var/lib/beszel-agent/fingerprint
  printf '%s\n' '<hub public key>' | install -m 0400 -o beszel /dev/stdin /etc/beszel-agent/key
  shred -u "$d/token" "$d/fingerprint"
  rmdir "$d"
)
```

**5. Environment, unit and name resolution.**

```sh
cat > /etc/beszel-agent/env <<'EOF'
KEY_FILE=/etc/beszel-agent/key
DATA_DIR=/var/lib/beszel-agent
HUB_URL=https://<monitor_private_hostname>
DISABLE_SSH=true
TOKEN_FILE=/etc/beszel-agent/token
EOF
chmod 0644 /etc/beszel-agent/env

cat > /etc/systemd/system/beszel-agent.service <<'EOF'
[Unit]
Description=Beszel Agent Service
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
EnvironmentFile=/etc/beszel-agent/env
ExecStart=/usr/local/bin/beszel-agent
User=beszel
Restart=on-failure
RestartSec=5
StateDirectory=beszel-agent

NoNewPrivileges=yes
KeyringMode=private
LockPersonality=yes
ProtectClock=yes
ProtectHome=read-only
ProtectHostname=yes
ProtectKernelLogs=yes
ProtectSystem=strict
PrivateTmp=yes
RemoveIPC=yes
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 /etc/systemd/system/beszel-agent.service

h=<monitor_private_hostname>
sed -Ei "/^\S+\s+${h//./\\.}(\s|$)/d" /etc/hosts
echo "<edge tailnet IPv4> $h" >> /etc/hosts
systemctl daemon-reload && systemctl enable --now beszel-agent && systemctl restart beszel-agent
```

The `${h//./\\.}` form needs bash. The two `/etc/hosts` lines replace any earlier line for that name, as the role does; run
this block again if the edge's tailnet address, the env or the unit changes (the restart applies it).

**6. Verify.** `systemctl is-active beszel-agent` prints `active`, and `journalctl -u beszel-agent -n 30` shows the agent
starting with no error lines (`Restart=on-failure` retries every 5 s while the hub is unreachable). In the hub, system
`backup` turns up within a minute; a system that stays down means the token, the pinned fingerprint or the `/etc/hosts` line
is wrong.

**Rules.** Never run `beszel-agent update` and install no update timer or cron: the pin is the platform's. A rebuilt host
repeats these steps with the same pair; the hub accepts it under the old system because the fingerprint is pinned.

**Upgrade (manual).** When the instance's platform pin moves, repeat step 3 (download, verify, new
`/usr/local/lib/beszel-agent/<version>/` directory, `ln -sfn`) with the new `<version>` and `<sha256>`,
then `systemctl restart beszel-agent`. Keep the old version directory until the agent is up, then remove it.
