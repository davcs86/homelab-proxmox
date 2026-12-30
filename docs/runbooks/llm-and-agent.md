# Local LLM guest (`tag:llm`) and a VM whose service has its own repository (`tag:agent`)

Two guests of a Proxmox site, both **contained** (below): an unprivileged Debian 13 LXC that serves models with Ollama on the host's
integrated GPU (`playbooks/llm.yml`, role `llm_host`), and a Debian 13 VM whose service, an agent, has its own repository
(`playbooks/service-vm.yml`). Paths are the instance's (the config repository's) unless they say otherwise; every value below is invented.

| Guest | Listens | Reached by |
|---|---|---|
| LLM guest | Ollama on its tailnet address, port 11434; nothing on the LAN | the agent's tag (a policy grant), `tag:ci` on 22 |
| Service VM | what its service publishes: nothing, for the agent | the site's CI tag on 22 |

## A contained guest

`contained: true` on a guest of `nodes/<site>.yml` means the guest may reach the internet and the tailnet and nothing else on the LAN.
Three layers hold that, each checked on every run:

| Layer | What | Installed by | Checked by |
|---|---|---|---|
| Proxmox firewall | `/etc/pve/firewall/<vmid>.fw`: outbound to private ranges dropped except DHCP and DNS to `lan.dhcp`/`lan.dns` and Tailscale's UDP 41641 to its peers: the site's other contained guests and those its `lan_peers` names; inbound only that port from them | `root-only.sh` (**add-guest**), with `firewall=1` on the guest's NIC | **proxmox-host** in either mode (`root-only.sh --check`), and `pve-heartbeat` every minute (`guest-firewall`) |
| Table `inet homelab` in the guest | the same rules from inside, plus no forwarding to the LAN from containers; IPv6 off on the LAN interface | role `contained_guest` | the guest's probe (`egress-table`, `lan-drift`) |
| Address | a fixed MAC in the site file and `lan_address`, the lease the router reserves for it | the owner, on the router | the role (it refuses another address) and the probe |

The node filters guests only: its datacenter firewall is on and its **host** firewall is off, so nothing about reaching the host itself
changes. Both switches are the owner's, set once by hand as root (`proxmox-nodes.md` § Guests lists what only root does):

```sh
printf '[OPTIONS]\n\nenable: 0\n' > /etc/pve/nodes/<node>/host.fw     # first: the host stays unfiltered
printf '[OPTIONS]\n\nenable: 1\n' > /etc/pve/firewall/cluster.fw      # then: guests' rules take effect
pve-firewall status                                                    # Status: enabled/running
```

`root-only.sh` refuses to install a contained guest's rules while either switch is the other way, and never writes either file. Log in
to the host from the LAN once more after the switch, the way you always do, before closing the session you made it from.

A contained guest states `lan_address`, `nameserver`, `backup` (`daily`: exactly one `backup_jobs` entry covers it; `none`: none does),
one NIC with `mac`, and the site states `lan` (`host_address`, `subnet`, `gateway`, `dhcp`, `dns`). `compat-check.py` checks the address
against the subnet and the other addresses, and the backup choice against `backup_jobs`.

`lan_peers: [<guest>]` names guests that are not contained and state a `lan_address` (checked the same way). Without it, two tailnet
machines of which one is contained and the other not talk through a relay; with it they talk directly over UDP 41641, and nothing else.
It takes both a rewrite of the host's firewall file (**proxmox-apply** or **add-guest**) and the guest's own converge: with only
one of them the path stays relayed, and nothing reports it.

## Memory budget

`memory_budget` in the site file (per member in a cluster) makes **home-check** add up every guest that exists, the ARC cap, the
host's reserve and the GPU's shared memory, and fail a pull request that goes over the host's memory:

```yaml
memory_budget:
  mem_total_mib: 30864      # MemTotal of /proc/meminfo; proxmox-host in check mode compares it (128 MiB of difference pass)
  host_reserve_mib: 2048
  gpu_carveout_mib: 1024    # the BIOS's fixed carve-out (mem_info_vram_total); compared too
  gpu_shared_mib: 10240     # what Ollama may take of shared GPU memory (GTT), counted as if always in use
```

An integrated GPU takes model memory from the host's RAM, outside the container's `memory`. `llm_host` gives Ollama `gpu_shared_mib`
as its ceiling (`OLLAMA_GPU_OVERHEAD` is the rest of what the driver offers), and a watchdog in the guest stops Ollama when the
driver's own counter goes over it; the probe reports `gtt-over-budget`.

Its prompt cache is in the container's `memory` instead: `llm_host_prompt_cache_mib` (2048) and `llm_host_context_checkpoints` (12)
bound it. Ollama passes both to llama-server; `journalctl -u ollama | grep 'cache state'` shows the limit in force.

## The LLM guest

Site file (the guest), then inventory:

```yaml
- name: llm
  kind: lxc
  vmid: 120
  template: debian-13-standard_13.1-2_amd64.tar.zst
  cores: 6
  memory: 4096
  disks: [{storage: local-zfs, size: 48}]
  network: [{name: eth0, bridge: vmbr0, ip: dhcp, mac: "BC:24:11:00:00:78"}]
  nameserver: 192.0.2.1
  features: [nesting]
  root_only: [tun, "dev:/dev/dri/renderD128:gid=992"]   # gid: the template's `render` group (getent group render)
  contained: true
  lan_address: 192.0.2.50
  backup: none                                           # models are pulled again; nothing else is kept
  heartbeat_endpoint: home_guest-llm
  heartbeat_probe: true
  options: {unprivileged: true, swap: 0}
```

```yaml
llms:
  hosts:
    llm:
      tailnet_host_tag: tag:llm
      llm_models:
        - name: "some-model:9b"
          digest: 0123…   # 64 hex: what `ollama list`'s ID abbreviates, read once from a pull the owner trusts
```

The guest is also in `guests`. **add-guest** creates it, passes the render node (root does that, by `root-only.sh`), installs the
firewall file and makes first contact; then the **guest** play, then the `llm` play (both by **guest**, with the guest's name). The role installs Ollama from the release archive
pinned by SHA-256 (`pins.yml`), Mesa's Vulkan driver at a held version, binds Ollama to the tailnet address only, pulls each model and
fails if the digest it holds is not the pinned one (upstream moved the tag: the owner signs off a new digest). A new Ollama or model is
a pin change and a release, never an in-place upgrade.

## A VM whose service has its own repository

Group `service_vms` (and `guests`) of the inventory, converged by `playbooks/service-vm.yml`: users, sshd, Tailscale, Docker, the
Beszel agent, the egress table, swap and the probe. The service's own play does the rest: it can live in a
repository of its own, which `home-play.yml` runs at `code_repository` and `code_ref`. The instance names it once, as the host's
`guest_code` in the inventory (`repository`, `ref`, `playbook`); `home-guest.yml` then runs it after the plays here.

The VM needs `options.agent: true` (the host reads its verdict through the guest agent), `secrets: node`, `backup: daily` with one job
that covers it, and the contained keys above. Order: **add-guest**, which also runs the `service-vm` play and then the
service's own, as **guest** does later.

- `contained_guest_swap_mib` in the inventory: compressed swap in the VM's own RAM.
- `contained_guest_probe_fragments: [<name>]`: the probe also runs the checks of `/etc/homelab/probe.d/<name>.json`, which the
  service's deploy writes. Until that file exists the probe says `probe-config`. Each file is checked by itself, so two may hold the same
  keys; the causes of a file with a `name` start with it (`helperbot-hermes`).

## Heartbeats and what a red one means

Each guest writes `/run/homelab/heartbeat` every two minutes (`<epoch> ok` or `<epoch> <cause>`); the host's `pve-heartbeat` reads it
(`pct exec`, or the guest agent for a VM) and pushes the guest's monitor, so neither guest needs a route to the edge.

| Cause | Meaning | First look |
|---|---|---|
| `guest-firewall` | the node does not filter this guest (a switch is off, or the NIC lost `firewall=1`) | `pve-firewall status`; **proxmox-host** check names what differs |
| `probe-stale`, `probe-unreadable` | the guest wrote nothing for 11 minutes, or the host cannot read it | `systemctl status homelab-probe.timer` in the guest; the guest agent of a VM |
| `ollama` | Ollama does not answer on the tailnet address | `journalctl -u ollama` |
| `ollama-cpu-spill` | a loaded model is partly on the CPU | the model or context is too large for `gpu_shared_mib` |
| `gtt-over-budget` | the driver reports more shared GPU memory in use than the budget | the watchdog has stopped Ollama; `journalctl -u ollama-gtt-watchdog` |
| `hermes` | the container is not healthy: gateway not running, Discord not connected, or its state file is stale | `docker logs hermes` |
| `hermes-config` | Hermes's own settings file (`/opt/data/config.yaml`) does not parse and no copy that parses is held | `journalctl -t hermes-config-guard`; the copies in `/var/lib/homelab/hermes-config` |
| `mcp-auth-<name>` | Hermes cannot use that MCP server's token; causes listed below this one are not shown while it stands | sign in again (its repository's runbook) |
| `memory-unreachable` | the memory guest's API does not answer from the agent VM | the memory guest's own monitor; the policy's grant on 8000 |
| `honcho-db`, `honcho-api`, `honcho-deriver` | on a memory guest: a container of the project is not running or does not answer | `systemctl status memory`; `docker logs memory-api` |
| `honcho-queue` | on a memory guest: a message has waited more than 30 minutes for the deriver | `docker logs memory-deriver`; is the model on `llm` answering |
| `memory-dump-stale` | on a memory guest: no dump of the database in 26 hours | `systemctl status memory-dump.service` |
| `data-sync-stale` | the service's sync (`data_sync` in its file) has not ended well for as many minutes as the file allows | its unit's `journalctl` |
| `probe-config` | `/etc/homelab/probe.json`, or a file of `probe.d` it names, is missing or no JSON mapping | run **guest** with the VM's name |
| `lan-drift` | the LAN interface holds an address other than `lan_address` | the router's reservation |
| `egress-table` | table `inet homelab` is not loaded | `systemctl status homelab-egress` |
| `network-rule` | a table of the service's own (`nft_tables` in its file) is not loaded | the unit that loads it; run the service's own deploy |
| `job-cloud-pin` | a scheduled job names a provider, model or endpoint other than the local one | `/opt/data/cron/jobs.json` |
| `mcp-tools-drift` | the managed settings on the VM are not what the last run rendered | run the service's own deploy |

## Proving containment (after the first converge, and after any firewall change)

From inside each guest, as root; every line must fail except the last two:

```sh
curl -m 5 http://192.0.2.10:8006/        # the host's address on the LAN
curl -m 5 http://192.0.2.1/              # the router (DNS and DHCP to it still work)
ping -c 2 -W 2 192.0.2.60                # any other LAN machine
curl -m 5 -6 https://ifconfig.co/        # IPv6
curl -m 5 https://deb.debian.org/        # works
tailscale ping --c 2 <the edge's tailnet name>   # works
```

## Updating

**guest** with `mode: update` upgrades Debian packages with the pins held and never reboots. Ollama and Mesa move
only by a pin change in this repository's `pins.yml` (a release), a model only by its digest in the inventory, and a service VM's
service in its own repository.
