# Proxmox nodes

A site is one standalone Proxmox node or one cluster, described by `nodes/<site>.yml` in the config repository
(`schemas/site.schema.json`; example: `examples/instance-home/nodes/example.yml`). Terraform creates and adopts its guests,
Ansible (`pve_host`) configures its hosts, and every node-side job runs in the GitHub environment `proxmox-<site>`, which
scopes its secrets. GitHub does not enforce an environment's approval on a private repository, so nothing here relies on
it: a change reaches a host only with a typed input ([What you type](#what-you-type)). What stays manual is in this runbook.

`<site>` is the site's name and `<host>` a host's name: the site file's `host` (a cluster: a `members[].name`), which is
also its tailnet name and its inventory name. Other values are the example instance's (`example.com`, so the tailnet is
`*.ts.example.com` and headscale `https://hs.example.com`). "On the host" means as root, at the console or over SSH on the
LAN. Workflows are named by the `homelab-proxmox` workflow the config repository's caller runs (`home-proxmox-host.yml`
for its **proxmox-host** caller, and so on).

## Root access, and what a host must be

- **Root access on a Proxmox host is never changed by Terraform or Ansible** (owner, 2026-12-09): sshd's configuration,
  `/root`, the `root` account and password, `root@pam`, `/etc/pve/firewall/` and `/etc/network/interfaces`. Every host
  play and every Terraform apply or retire is wrapped in a root-access fingerprint (`scripts/root-fingerprint.sh`); a
  difference fails the run and latches `/var/lib/homelab/root-access-changed` (see [Root access changed](#root-access-changed)).
- **The rule covers the Proxmox hosts only.** Guests a guest play converges (`db`, the app VMs, the LLM and agent guests)
  keep the platform's `tailnet_host` sshd hardening, which closes root SSH on them. The backup VM gets no `tailnet_host`
  (backup-host runs only the Beszel agent), so its sshd stays as the owner set it. Root on the host still reaches any guest:
  `pct enter <vmid>` for an LXC, or the console (`qm terminal <vmid>` on a VM with `serial0`, or the web UI).
  The backup VM is also reached directly: the site's `NODE_SSH_KEY` logs in to it over SSH as `deploy`, with full sudo
  (the **guest** workflow, for the backup VM), and this fingerprint does not see that path.
- **A host runs Proxmox VE 9 (Debian 13)** on a ZFS root, with the directory storage `local` and the web UI on 8006;
  `pve_host`'s preflight refuses anything else. The host package pins in `playbooks/group_vars/all/pins.yml` are Debian 13
  builds.
- **The running kernel is pinned** (`proxmox-boot-tool kernel list` shows it under "Pinned kernel"); `pve_host` checks
  this and fails otherwise.
- **Change nothing on a host by hand while a `proxmox-<site>` job runs**: its closing fingerprint would latch your change.

## What you type

- **proxmox-apply is two runs.** The first, without `plan_sha256`, retires and plans: the plan passes the gate, is saved
  on the Terraform host next to the state, and the summary ends with "To apply this plan" and its SHA-256. Read the
  plan. The second run, with the same inputs and that SHA-256 in `plan_sha256`, applies exactly that file and nothing
  else. It refuses a plan no run admitted, a plan with another hash, and a plan made at another commit of the config
  repository; a later plan replaces the saved one, and Terraform itself refuses a plan once the state has moved. The
  first run's plan refuses a state that is not the one its own retire left (another run changed it in between): run it again. A
  caller that runs it for one guest (`target_guest`, as add-guest does) is two runs the same way.
- **After an apply, done or failed,** the run plans the site again to a temporary file the host deletes and puts the
  result under "After the apply" in its summary: `No changes.`, or what is left to do. A failed apply has dropped its
  saved plan; each guest Proxmox holds by then still gets its root-only settings in that run (a contained guest: its
  firewall file and NIC flag). Read the summary, fix the cause, and run proxmox-apply's two runs again.
- **proxmox-host `converge` and proxmox-upgrade** run only with the site's name typed in `confirm`; a first job with no
  environment and no secret checks it. `mode: check` needs none.
- **A mistyped `site` or `environment` ends proxmox-plan and a guest play's run (`home-play.yml`) in their first job**, which
  has no environment and no secret: GitHub creates the environment a job names when that job starts, so the job that
  names it starts only for a site the instance has.
- **A run from a ref `allowed_refs` does not admit ends in the first job** of every workflow here that reads a
  secret; the default admits `refs/heads/main` only (`README.md`, "Calling a workflow").

## A new node

The order, what to read on the host first and what the first onboarding got wrong: `new-node-checklist.md`.

### 1. Keys and the environment

On your machine, two new keys for the site (no passphrase; CI holds the private halves):

```sh
ssh-keygen -t ed25519 -N '' -C homelab@<site> -f homelab-<site>   # homelab's SSH key
ssh-keygen -t ed25519 -N '' -C sops@<site> -f sops-<site>         # the node's age key (SOPS, ssh-ed25519 recipient)
```

In the config repository: Settings → Environments → New environment `proxmox-<site>`, with yourself as required
reviewer, then:

```sh
gh secret set NODE_SSH_KEY --env proxmox-<site> < homelab-<site>
gh secret set SOPS_AGE_SSH_PRIVATE_KEY --env proxmox-<site> < sops-<site>
```

Keep `homelab-<site>` and `sops-<site>` until the hardening checks of step 6 pass (they re-run the preflight); nothing
else needs either private half.

### 2. On the host

```sh
apt-get install -y sudo
useradd -m -s /bin/bash homelab
install -d -m 0700 -o homelab -g homelab /home/homelab/.ssh
printf '%s\n' '<homelab-<site>.pub, one line>' > /home/homelab/.ssh/authorized_keys
chown homelab:homelab /home/homelab/.ssh/authorized_keys && chmod 0600 /home/homelab/.ssh/authorized_keys
printf 'homelab ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/homelab
chmod 0440 /etc/sudoers.d/homelab && visudo -cf /etc/sudoers.d/homelab
sshd -T -C user=homelab,host=x,addr=100.64.0.1 | grep -Ei '^(allow|deny)(users|groups) '
```

The last command prints nothing, or lines that admit `homelab`; otherwise fix sshd by hand (a root-access setting).

Pin the running kernel, and read the host key for the config PR:

```sh
proxmox-boot-tool kernel pin "$(uname -r)" && proxmox-boot-tool refresh
awk '{print "<host>", $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub
```

Tailscale at the platform's pin (`tailscale_package_version` in the platform's `versions.yml` at your config's platform
pin), held, as first contact installs it in guests:

```sh
. /etc/os-release
curl -fsSL -o /usr/share/keyrings/tailscale-archive-keyring.gpg "https://pkgs.tailscale.com/stable/debian/$VERSION_CODENAME.noarmor.gpg"
printf 'Types: deb\nURIs: https://pkgs.tailscale.com/stable/debian\nSuites: %s\nComponents: main\nSigned-By: %s\n' \
  "$VERSION_CODENAME" /usr/share/keyrings/tailscale-archive-keyring.gpg > /etc/apt/sources.list.d/tailscale.sources
apt-get update && apt-get install -y "tailscale=<version>" && apt-mark hold tailscale
systemctl enable --now tailscaled
```

The tailnet join waits for step 4: headscale takes `tag:<site>` only once the policy that owns it is deployed.

### 3. The config PR

- **`nodes/<site>.yml`**, valid against the schema (`home-check` runs `scripts/compat-check.py` on it): `site`, `kind`,
  `host`, `heartbeat`, `arc_max_mib` (the ZFS ARC cap in MiB; a cluster: per member), `zram_swap_mib` (optional: compressed swap in RAM, MiB; a cluster: per member), `zram_swap_algorithm` (optional: its compression, `zstd` for the best ratio), `ssh_public_key` (`homelab-<site>.pub`), `data_roots`, `storage`, `backup_jobs`, `images`,
  `templates`, `guests` (empty until you adopt or add one).
  When the Proxmox node's own name (`hostname`, `/etc/pve/nodes/<node>`) is not the tailnet name, a standalone site adds
  `node: <that name>`: Terraform addresses the node by it, and every run still reaches `host`.
  The role also masks `tmp.mount`, so `/tmp` is on the root pool, not in RAM, from the host's next reboot (yours to do).
- **Inventory** (`inventory/hosts.yml`): the host in group `proxmox_hosts` (the group `playbooks/proxmox-host.yml` runs on),
  with `pve_host_zfs_reserve_gib`. The workflows pass the hosts' tailnet addresses as
  `proxmox_host_addresses` and reach them as `homelab`, through sudo, with the host's name as `HostKeyAlias` in `inventory/known_hosts`:

  ```yaml
  proxmox_hosts:
    hosts:
      <host>:
        pve_host_zfs_reserve_gib: <GiB>
    vars:
      ansible_host: "{{ proxmox_host_addresses[inventory_hostname] }}"
      ansible_user: homelab
      ansible_ssh_common_args: >-
        -o HostKeyAlias={{ inventory_hostname }} -o StrictHostKeyChecking=yes
        -o UserKnownHostsFile={{ inventory_dir }}/known_hosts
  ```
- **`inventory/known_hosts`**: the line from step 2.
- **`.sops.yaml`**, before the default rule (sops takes the first match). Keys are `ssh-ed25519` public keys: yours
  (`sops_owner_recipient`), the node's (`sops-<site>.pub`) and `production`'s. `check-instance` requires exactly these
  sets, and the node's key in no other rule:

  ```yaml
  - path_regex: secrets/nodes/<site>/heartbeat\.sops\.yaml$
    age: <owner key>, <node key>, <production key>
  - path_regex: secrets/nodes/<site>/.*\.sops\.yaml$
    age: <owner key>, <node key>
  ```
  The first node also sets `sops_owner_recipient: <owner key>` in `inventory/group_vars/all/`; the host's weekly config
  backup is encrypted to it too.
- **Policy** (`policy/policy.hujson`): `tag:<site>` and `tag:ci-<site>` in `tagOwners`; a grant from `tag:ci-<site>` to
  `tag:<site>` on `tcp:22` only (`tag:ci` never reaches a host); one from `tag:<site>` to `tag:edge` on `tcp:443` (the
  heartbeat); one from `tag:edge` to `tag:<site>` on `tcp:8006`, for the edge's Gatus to probe the web UI port (an
  `edge_monitors` entry like the example's `proxmox-host`: `url: tcp://<host>.ts.example.com:8006`, `client: tailnet`,
  `[CONNECTED] == true`); `tests` that `tag:ci-<site>` reaches `tag:<site>:22` and `tag:ci` does not.
- **The heartbeat**: an `edge_monitors` entry like the example's `proxmox-heartbeat`, with `site: <site>` and
  `key: gatus_heartbeat_<host>_token` (the key `pve_host` reads); its Gatus endpoint (`<group>_<name>`) is the site
  file's `heartbeat.endpoint`.
- **A heartbeat for a guest** (optional): the guest's `heartbeat_endpoint` in the site file, and an `edge_monitors`
  entry with `kind: heartbeat`, `site: <site>` and `key: gatus_heartbeat_guest_<name, - as _>_token`. The host's
  `pve-heartbeat` pushes it each run: up while Proxmox reports the guest running and it answers (a container runs a
  command; a VM with `options.agent` answers an agent ping), otherwise `stopped` or `no-answer`. Nothing is installed in
  the guest. A guest set `state: down` is not pushed: the PR that sets it down removes its monitor. It shows the guest
  is up on its host, not that the guest reaches the edge; with the host down, every guest's heartbeat is silent too.
  After adding one: `init-secrets` with `fill_missing`, `deploy`, then `proxmox-host` converge.

### 4. After the merge

1. **init-secrets** with `fill_missing`: writes the heartbeat token to `secrets/nodes/<site>/heartbeat.sops.yaml`.
2. **deploy**, with its typed `confirm`: headscale enforces the new tags, Gatus gets the endpoint.
3. On the host, join as `<host>` with `tag:<site>`: `tailscale up --login-server https://hs.example.com --hostname <host>
   --accept-dns=false --accept-routes=false`, then **node-admin → approve-device** with `tags: <site>` (or a one-hour
   pre-auth key with `--tags tag:<site>`, the platform's `docs/runbooks/tailnet-devices.md`). **node-admin →
   list-devices** shows `<host>` with `tag:<site>`.
4. **node-admin → mint-key**, the site's first CI key: `tag: ci-<site>`, `expiry_hours: 2160` (90 days), `reusable` and
   `ephemeral` on, `recipients: <node key>,<owner key>`, `path: secrets/nodes/<site>/ci-authkey.sops.yaml`. The edge warns
   through ntfy 14 days before it expires; the same run rotates it.

### 5. Preflight (pass 0)

From a tailnet device the policy lets reach `<host>:22` (the rules above grant only `tag:ci-<site>`: add a grant for
your device, or run it to the LAN address, which leaves the tailnet path to the first **proxmox-host** run):

```sh
ssh -i homelab-<site> -o IdentitiesOnly=yes homelab@<host>.ts.example.com sudo -n true && echo ok
```

`ok` is the pass. A refusal is fixed by hand on the host: the firewall must admit tailnet `tcp/22`, and sshd must admit
`homelab` (`AllowUsers`, `AllowGroups`, a `Match` block: the check in step 2).

### 6. Manual hardening

SSH hardening, the host firewall and the web UI's two-factor are root access, so they are yours, at the console or over
the LAN. Each change keeps two safeguards: the new login is proven in a second session before anything is closed, and
an automatic revert is armed with `at` before sshd or the firewall changes.

```sh
command -v at || apt-get install -y at
```

**SSH: keys only.**

1. Your public key for root, compared with `ssh-keygen -lf <key>.pub` on your machine:
   `printf '%s\n' '<your public key>' >> /root/.ssh/authorized_keys && ssh-keygen -lf /root/.ssh/authorized_keys`.
2. In a **second** terminal, keeping the first one and the console open:
   `ssh -o IdentitiesOnly=yes -i <key> root@<LAN address>` logs in without a password (`<key>`: the key's file, or its
   `.pub` when an agent holds it; with an agent holding many keys, `IdentitiesOnly` keeps sshd from stopping after about
   six tries).
3. Arm the revert, then change:

   ```sh
   echo 'rm -f /etc/ssh/sshd_config.d/10-hardening.conf && systemctl reload ssh' | at now + 10 minutes
   printf '%s\n' 'PasswordAuthentication no' 'KbdInteractiveAuthentication no' 'PermitRootLogin prohibit-password' \
     'AllowAgentForwarding no' > /etc/ssh/sshd_config.d/10-hardening.conf
   sshd -t || rm -f /etc/ssh/sshd_config.d/10-hardening.conf
   systemctl reload ssh
   sshd -T -C user=root | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|allowagentforwarding) '
   ```
   `sshd -T` shows `no`, `no`, `without-password` (sshd's spelling of `prohibit-password`) and `no`; the first value
   wins, so an earlier file in `sshd_config.d/` can override these.
4. In a **new** terminal: the key login of step 2 works, `ssh -o PubkeyAuthentication=no root@<LAN address>` ends in
   `Permission denied (publickey)`, and the preflight of step 5 still prints `ok`.
5. Keep it: `atq`, then `atrm <job>`. Without that, the revert runs ten minutes after arming. Keep the root password:
   the web UI and the console use it.

**Firewall: tailnet and LAN only.** On a node with no `cluster.fw` yet (a cluster shares one):

```sh
rm -f /root/cluster.fw.before
[ ! -e /etc/pve/firewall/cluster.fw ] || cat /etc/pve/firewall/cluster.fw > /root/cluster.fw.before
echo 'if [ -f /root/cluster.fw.before ]; then cat /root/cluster.fw.before > /etc/pve/firewall/cluster.fw; else rm -f /etc/pve/firewall/cluster.fw; fi; pve-firewall restart' \
  | at now + 10 minutes
cat > /etc/pve/firewall/cluster.fw <<'EOF'
[OPTIONS]
enable: 1
policy_in: DROP
policy_out: ACCEPT

[RULES]
IN ACCEPT -source 100.64.0.0/10 -p tcp -dport 22,8006
IN ACCEPT -source <LAN CIDR> -p tcp -dport 22,8006
IN ACCEPT -p icmp
EOF
pve-firewall compile && pve-firewall restart && pve-firewall status
```

A `compile` error: run the revert line by hand now. Otherwise `status` says `enabled/running`; then, in fresh sessions
while the revert is still armed: SSH and `https://<tailnet address>:8006` over the tailnet from a device off the LAN, SSH
over the LAN, and the preflight. Then `atq` and `atrm <job>`. Guest traffic on the bridge is not filtered by this.

**Web UI two-factor.** Datacenter → Permissions → Two Factor → Add → TOTP, for `root@pam`, plus Recovery Keys kept
offline. `pveum user tfa list root@pam` lists them; log in once from a fresh browser to prove it.

Once the SSH and firewall checks above have passed, delete `homelab-<site>` and `sops-<site>` from your machine: CI holds
both private halves.

### 7. The first host runs

**proxmox-host** (`home-proxmox-host.yml`: `site`, `mode`; `confirm`: the site's name, for a converge) with `mode: check`,
then `converge`, then `converge` again:
the second converge reports `changed=0`, and each run's closing fingerprint step prints `root access unchanged`. `check`
is the verify; it fails while the host's Tailscale is not the platform's pin, held, and up as `<host>` with `tag:<site>`,
or while the running kernel is not the pinned one.
`rotate_token: true` re-creates `terraform@pve`'s token. The play's output and the root-only check's go to the run's log, and
what the hosts hold to its summary, at the end of the run and only when the log guard found no decrypted value in them:
nothing of the play shows while it runs. Then adopt the node's existing guests, or add new ones
([Guests](#guests)).

## Guests

- **Every configured guest, the db host included, has an explicit `tailnet_host_tag`** in the inventory, and its
  inventory name is its site-file name. Breaking for an existing db: set `tailnet_host_tag: tag:db` on the db host
  before running **guest** for the database host at this version, or `tailnet_host`'s argument check fails the play.
- **Each configured guest's inventory entry** reads both host-key files: its `ansible_ssh_common_args` hold
  `-o HostKeyAlias=<guest> -o StrictHostKeyChecking=yes` and `-o "UserKnownHostsFile={{ inventory_dir }}/known_hosts
  {{ inventory_dir }}/known_hosts_guests"`, since **pin-host-key** writes only `known_hosts_guests`.
- **`configure: false`** (as the example's `backup`): Terraform only. No inventory entry, no `known_hosts` line, no first
  contact, no play. add-guest creates it and skips the join key, first contact, the host-key pin and the plays.
- **Adopting an existing guest:** `adopted: true`, with `options`, `root_only` and the rest as the guest has them (fill
  absent `options` from `pct config <vmid>` / `qm config <vmid>`: on an adopted VM an unset `agent`, `cpu`, `ostype`,
  `serial0` or `scsihw` whose live value is not the provider's default shows as a change; on an LXC, `swap`). Then
  **proxmox-apply**: its plan must only import ("0 to add, 0 to change, 0 to destroy"), and each imported guest must
  already hold exactly its `root_only` (`root-only.sh --check`). Any other line fails the run: fix the site file, never
  apply. Apply the import; the next **proxmox-plan** prints "No changes". A guest that cannot pass both stays
  `unmanaged_reason: <why>`; so does one whose raw `lxc.*` lines `root_only` cannot express. An adopted configured guest
  with no line in `known_hosts` or `known_hosts_guests` has its host key in the apply's summary: pin it with
  **node-admin → pin-host-key** (`host`: its inventory name, `public_key`: that key).
- **Adding a guest:** the guest's site-file entry, inventory entry and tag with grants in one PR; merge; **deploy**; then
  **add-guest** (`site`, `guest`), two runs as proxmox-apply is: without `plan_sha256`, the join key (`mint-key`), the
  images and the targeted plan; with the SHA-256 that run prints, the apply with first contact, `pin-host-key` and the
  plays. Merge nothing between the two: the plan is admitted at one commit. A failed run is resumed by running both
  again. Add guests **one at a time**: parallel runs push the same `ci-authkey.sops.yaml` and `known_hosts_guests`. First contact refuses an `adopted` guest: it would
  restart a serving guest.
- **Retiring:** `retired: true`, merged; **proxmox-apply**'s `retire` job snapshots the state and `terraform state rm`s
  it. The guest keeps running; deleting it is yours, in Proxmox. When you delete it, also delete
  `/var/lib/homelab/first-contact/<guest>.<vmid>.done` on its node: a guest later re-added with the same name and vmid
  would otherwise skip first contact's restart. A later PR removes the entry.
- **A guest set up or down (`state`):** only on a guest Terraform creates (never with `adopted`, `retired` or
  `unmanaged_reason`), and from its first entry: such a guest lives in Terraform's `disposable` resources, the only ones
  without `prevent_destroy`. `state: up` is a new guest like any other: **add-guest** creates it. `state: down`, merged,
  then **proxmox-apply**: the plan's summary lists it under "Destroys", the gate admits a destroy of no other guest, and
  the apply destroys it **with its disks**, then forgets its first contact on every host. Afterwards remove its tailnet
  node (**node-admin → remove-device**). `state: up` again, merged, then **add-guest**: a new guest from its template,
  with nothing of the old one. A guest without `state` is never destroyed, and `state` added to one already created
  fails the plan (`prevent_destroy`): Terraform has no route from a protected guest to a destroy.
- **`secrets: node`** guests run in `proxmox-<site>` with `NODE_SSH_KEY`, from `secrets/nodes/<site>/guests/<guest>.sops.yaml`
  ([Node-scoped secrets](#node-scoped-secrets)); `tag:ci-<site>` needs a `tcp:22` grant to its tag.

## Node-scoped secrets

`production` cannot open `secrets/nodes/<site>/`; you create and rotate a `secrets: node` guest's file locally. Your key
opens every file:

```sh
export SOPS_AGE_SSH_PRIVATE_KEY_FILE=~/.ssh/<the private half of sops_owner_recipient>
sops edit secrets/nodes/<site>/guests/<guest>.sops.yaml      # created encrypted to you and the node by .sops.yaml
sops decrypt --extract '["<name>"]' secrets/nodes/<site>/guests/<guest>.sops.yaml
```

The file holds the names the guest's play would read from `home.sops.yaml`. A value two scopes need (a DB role password
a `secrets: node` app uses) is in both files, set and rotated in both, then each side's play runs. After a recipient
change in `.sops.yaml`: `sops updatekeys -y <file>` for every file under `secrets/nodes/<site>/`.

## Host upgrade

**proxmox-upgrade** (`home-proxmox-upgrade.yml`: `site`, `confirm` (the site's name, typed), and `kernel`, empty or the
typed `upgrade kernel`) runs
`scripts/host-upgrade.sh` on each host in turn, as `homelab`, through sudo, and stops at the first refusal or failure. It holds
`/var/log/homelab/upgrade.lock`, then:

```sh
apt-get -q update
apt-get -s -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade   # the plan
zfs snapshot "$(findmnt -n -o SOURCE /)@pre-upgrade-<UTC stamp>"
LC_ALL=C DEBIAN_FRONTEND=noninteractive UCF_FORCE_CONFFOLD=1 \
  apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade \
  > /var/log/homelab/upgrade-<UTC stamp>.log 2>&1
```

Before the snapshot it refuses any removal (`Remv`, `Purg`), any `tailscale` line (a held package never appears, so its
hold is missing), a `pve-manager` major change, and a kernel change without `upgrade kernel`. Configuration files keep
your version. The root-access fingerprint before and after goes to the summary; a difference is reported, never latched.
Nothing reboots. What a host printed reaches the run's log and summary at the end, through the log guard, as proxmox-host's
does; `checkout: main` reads the config repository's newest `main`, not the calling commit.

- **A new kernel:** `proxmox-boot-tool kernel pin <new version> --next-boot`, `proxmox-boot-tool refresh`, reboot (it
  boots once; a hang and a power cycle fall back to the pinned kernel); after a clean boot,
  `proxmox-boot-tool kernel pin <new version>` and `proxmox-boot-tool refresh`.
- **The upgrade is detached:** it runs in its own session and survives the SSH channel. After a cancel or a timeout it
  keeps running on the host. Before anything else runs against that host:

  ```sh
  flock -n /var/log/homelab/upgrade.lock true && echo "no upgrade running" || echo "an upgrade is still running"
  ls -t /var/log/homelab/upgrade-*.log | head -n 1 | xargs tail -n 30
  ```
- **Refused for a removal** (a Debian t64 rename, a Proxmox package rename): upgrade by hand on the host, at the console,
  with no `proxmox-<site>` job running. From a checkout of this repository, before it
  `ssh root@<LAN address> bash -s save < scripts/root-fingerprint.sh`, and after it
  `ssh root@<LAN address> bash -s report < scripts/root-fingerprint.sh` (reports, never latches). The upgrade:

  ```sh
  zfs snapshot "$(findmnt -n -o SOURCE /)@pre-upgrade-$(date -u +%Y%m%dT%H%M%SZ)"
  apt-get update
  apt-get -s -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade | grep -E '^(Inst|Remv|Purg) '
  DEBIAN_FRONTEND=noninteractive apt-get -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
  ```
  Read every `Remv`/`Purg` line first: each must be a rename whose new package is in the `Inst` lines.
- **Refused for `tailscale`:** its hold is missing. `apt-mark hold tailscale`, then run **proxmox-upgrade** again.
- **Interrupted** (a lost console, a power cut): `dpkg --configure -a`, then run **proxmox-upgrade** again.
- **A stray snapshot:** a run whose apt hit the dpkg lock (another apt running) fails after its snapshot and leaves a
  `pre-upgrade-*` snapshot behind; prune it as below.
- **Pruning:** `pre-upgrade-*` snapshots and `upgrade-*.log` files are never pruned automatically, nor Terraform's
  `tf-apply-*` and `tf-retire-*` snapshots of `<root pool>/homelab-terraform`:

  ```sh
  zfs list -H -t snapshot -o name -s creation | grep -E '@(pre-upgrade|tf-apply|tf-retire)-'
  zfs destroy <dataset>@pre-upgrade-<stamp>
  ls /var/log/homelab/upgrade-*.log && rm /var/log/homelab/upgrade-<stamp>.log
  ```

## Tailscale on a host

Never upgraded by a job: restarting `tailscaled` would cut the run's own SSH session. When the platform's
`tailscale_package_version` moves (a platform bump), **proxmox-host** `check` fails until the host matches. On the host,
at the console or over the LAN, with no `proxmox-<site>` job running:

```sh
apt-get update && apt-cache madison tailscale | grep -F '| <version> |'
apt-get install -y --allow-change-held-packages "tailscale=<version>" && apt-mark hold tailscale
dpkg-query -W -f='${Version} ${db:Status-Want}\n' tailscale     # <version> hold
tailscale status | head -n 1
```

Then **proxmox-host** `check`.

## Root access changed

A run whose closing fingerprint differs from its opening one fails and adds the changed keys (never values) to
`/var/lib/homelab/root-access-changed`; while it exists the host's heartbeat reports `root-access-changed` and Gatus
alerts. Nothing restores the settings. On the host:

```sh
cat /var/lib/homelab/root-access-changed      # sshd.<setting>, /root/.ssh/authorized_keys, shadow.root, /etc/pve/firewall/cluster.fw, /etc/network/interfaces
```

Find what changed them (the failed run's log, `/var/log/apt/history.log`, your own work). Once you accept or have undone
it: `rm /var/lib/homelab/root-access-changed && systemctl start pve-heartbeat.service`.

## Removing a root-only setting

Automation only adds `root_only` items. To remove one: a PR that drops it from the guest's `root_only`, merged first (an
apply never re-adds what the site file no longer lists), then on the guest's node:

| Item | By hand |
|---|---|
| `keyctl`, `fuse`, `mount:<fs>` | `pct config <vmid>`, then `pct set <vmid> --features <the same list without it>` (keep `nesting` and the other site `features`) |
| `tun` | remove `lxc.cgroup2.devices.allow: c 10:200 rwm` and `lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file` from `/etc/pve/lxc/<vmid>.conf` (before any `[` section), or `pct set <vmid> --delete devN` for a `devN: /dev/net/tun` |
| `bind:<host>:<guest>` | remove `lxc.mount.entry: <host> <guest without the leading /> none bind,create=dir 0 0` from the same file |
| `hostpci:<id>` (VM) | `qm config <vmid>`, then `qm set <vmid> --delete hostpciN` for the slot passing it |

Each takes effect at the guest's next restart (`pct reboot <vmid>`; a VM: `qm shutdown <vmid> && qm start <vmid>`).

## Rebuilding a lost state

Terraform's state is `/var/lib/homelab/terraform/<site>/terraform.tfstate` on the site's Terraform host (the host, or
`state_host`), on the dataset `<root pool>/homelab-terraform`. It has no copy off the host; a lost or corrupt state is
rebuilt, not restored.

1. On that host, a corrupt state moves aside: `mv /var/lib/homelab/terraform/<site>/terraform.tfstate{,.lost}` and
   `rm -f /var/lib/homelab/terraform/<site>/plan.tfplan /var/lib/homelab/terraform/<site>/plan.gated`. A lost dataset comes back with **proxmox-host** `converge`.
2. A PR marking every guest that is not `retired` or unmanaged `adopted: true`: a guest neither adopted nor in the state
   is left out of every plan as waiting for add-guest.
3. **proxmox-apply**: adoption as in [Guests](#guests) (imports only, `root_only` matching, then "No changes" from
   **proxmox-plan**).

## Forming a cluster

The cluster path is built and tested in CI only; no pass has run it on hardware. A cluster's members share the site's
keys, environment, tags and `ci-authkey`; each has its own heartbeat.

1. Each joining node gets steps 2 and 4.3 of [A new node](#a-new-node) under its own name, with the site's
   `homelab-<site>.pub` and `tag:<site>`, and holds no guest (Proxmox refuses to join a node that does).
2. With no `proxmox-<site>` job running, on the first node `pvecm create <cluster name>`, then on each other node
   `pvecm add <first node's LAN address>`. Joining rewrites the node's `/etc/pve`, root's keys under `/etc/pve/priv`
   and its firewall with the cluster's: your act, never automation's.
3. A config PR: `kind: cluster`, `members` (each `name` and `heartbeat`; the old `host` and `heartbeat` move there),
   `state_host` (the old host, whose dataset holds the state); `member` on every guest, where it runs, and `adopted: true`
   on every guest that is not `retired` or unmanaged. Each member in `proxmox_hosts`, its line in `known_hosts`, and its
   own heartbeat monitor (`key: gatus_heartbeat_<member>_token`, `site: <site>`).
4. **init-secrets** with `fill_missing`, **deploy**.
5. Adopt again through the cluster's API: move the state aside as in [Rebuilding a lost state](#rebuilding-a-lost-state),
   **proxmox-host** `check` and `converge`, then **proxmox-apply** (imports only), then **proxmox-plan**: "No changes".

## A Proxmox major upgrade

**proxmox-upgrade** refuses a `pve-manager` major change. This release supports Proxmox VE 9 on Debian 13 only: its
preflight refuses another Debian release and its host pins are Debian 13 builds. Upgrade a node's major version only
once a `homelab-proxmox` release supports the new one and your config pins it; then follow Proxmox's own upgrade guide
for that version, at the console, with no `proxmox-<site>` job running, after a snapshot of the root dataset
(`zfs snapshot "$(findmnt -n -o SOURCE /)@pre-major-$(date -u +%Y%m%dT%H%M%SZ)"`), and Tailscale held. Then
**proxmox-host** `check`.
