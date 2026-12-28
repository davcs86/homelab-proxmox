# Local LLM guest (`tag:llm`) and agent VM (`tag:agent`)

Two guests of a Proxmox site, both **contained** (below): an unprivileged Debian 13 LXC that serves models with Ollama on the host's
integrated GPU (`playbooks/llm.yml`, role `llm_host`), and a Debian 13 VM that runs Hermes Agent in Docker (`playbooks/agent.yml`, role
`agent_host`). Paths are the instance's (the config repository's) unless they say otherwise; every value below is invented.

| Guest | Listens | Reached by |
|---|---|---|
| LLM guest | Ollama on its tailnet address, port 11434; nothing on the LAN | the agent's tag (a policy grant), `tag:ci` on 22 |
| Agent VM | nothing: Hermes publishes no port and its API server and web app are off | the site's CI tag on 22; people talk to it in Discord |

## A contained guest

`contained: true` on a guest of `nodes/<site>.yml` means the guest may reach the internet and the tailnet and nothing else on the LAN.
Three layers hold that, each checked on every run:

| Layer | What | Installed by | Checked by |
|---|---|---|---|
| Proxmox firewall | `/etc/pve/firewall/<vmid>.fw`: outbound to private ranges dropped except DHCP and DNS to `lan.dhcp`/`lan.dns` and Tailscale's UDP 41641 to the site's other contained guests (so two of them talk directly, not through a relay); inbound only that port from those guests | `root-only.sh` (**add-guest**), with `firewall=1` on the guest's NIC | **proxmox-host** in either mode (`root-only.sh --check`), and `pve-heartbeat` every minute (`guest-firewall`) |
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
firewall file and makes first contact; then the **guest** play, then **llm-host**. The role installs Ollama from the release archive
pinned by SHA-256 (`pins.yml`), Mesa's Vulkan driver at a held version, binds Ollama to the tailnet address only, pulls each model and
fails if the digest it holds is not the pinned one (upstream moved the tag: the owner signs off a new digest). A new Ollama or model is
a pin change and a release, never an in-place upgrade.

Tools: `browser`, `cronjob` and `vision` are off unless the inventory's `agent_disabled_toolsets` leaves them out, and
`agent_extra_toolsets` adds ones Hermes ships off (`kanban`). A scheduled job still cannot schedule jobs
(`cron.allow_agent_scheduling: false`) and a command that needs approval is denied in one (`approvals.cron_mode: deny`).

`agent_swap_mib` in the inventory gives the agent VM that much compressed swap in its own RAM (zram, `zstd`): a VM
has no swap allowance on the host as a container has. Check with `swapon --show` in the guest.

## Memory (Honcho)

`agent_memory: honcho` in the inventory gives Hermes a memory in Honcho, which runs on a memory guest
(`memory-host.md`): `agent_memory_host` names that guest and `agent_memory_workspace` (`household` without it) one of
its `memory_workspaces`. Hermes calls its API over the tailnet with that workspace's key.

- **People.** `agent_memory_people` is a list of `{name, discord}`: a message from that Discord ID lands in that
  name's memory. An ID not listed gets a peer named `unmapped-<id>`. A name is never renamed: delete and re-add.
- **The key** is `hermes_honcho_api_key` in the VM's secrets file: printed on the memory guest by `memory-key`, good
  for one workspace.
- **Settings.** `/etc/hermes-managed/honcho.json` is mounted read-only into Hermes's home. Memory is injected at the
  start of a session; Hermes's own `MEMORY.md` and `USER.md` are off, since every person would share them.
- **Private and public memory.** The role patches the plugin (`files/hermes-memory-split`) so a person has two Honcho
  peers: `<name>` for DMs and `<name>-public` for every other chat. Every chat is given the public one of every person in
  `agent_memory_people`; only a person's own DMs are given their private one. The patch fails the converge, changing nothing, when the plugin's code is not the pinned ref's: read
  the script against the new code before moving `honcho_plugin_ref`. A private Discord channel counts as a channel.
- **Channel history.** A mention in a channel gives the model the people's messages since Hermes's last reply there (up to
  50). The same patch keeps them out of memory: only the mentioning person's own message is saved, with the message it
  replies to when Discord quotes one.
- **Tool servers.** `agent_tool_servers` (name, repo, commit, port, tools_include; path and env if needed) runs each as a container of
  the Compose project `tools`, built on the guest from that commit by the repository's own Dockerfile: read-only, no capability, no
  published port, reached by Hermes alone over the network `hermes-tools`. Read the code at the commit before naming it, and hand
  Hermes only the tools it needs: every tool costs prompt on every turn. To move a server, change `commit`.
- **Checks.** Two kinds. Exact ones run in CI (`scripts/hermes-memory-split-test.py`): which memory a chat uses and
  is given. Behaviour ones replay prompts against the live model beside the gateway, as a fake Discord DM or channel
  from made-up people, and judge what is left behind (the family file, scheduled jobs, Honcho's peers, the reply):
  `systemctl start --no-block hermes-evals` on the guest, about 35 minutes of the one model slot, result and log in
  `/var/lib/homelab/hermes-evals/<time>.json|.log`. Each case is pass, fail or inconclusive; the model decides, so
  compare runs rather than trusting one. A run puts the family file and the jobs back as they were; Honcho cannot
  delete a peer, so empty `unmapped-9…` and `eval…` peers stay. Calls to Discord and to connected apps (a calendar)
  are refused, so a run neither reads nor writes them. Cases: `files/hermes-evals-cases.json`. The runner
  builds the agent with Hermes's internal gateway functions: reread it when `hermes_version` moves.
- **Family memory.** `agent_memory_family: true` turns Hermes's own notes file (`/opt/data/memories/MEMORY.md`) on as
  a memory every person shares, and tells Hermes when to write there: on an explicit request, or for a plan stated in
  a shared channel, never from a DM unasked. The model keeps that rule, nothing enforces it; the file is readable.
- **No calendar events.** The plugin `files/no-calendar-events` refuses every tool call that would create a calendar
  event, in Google Calendar or on a paired phone, whoever asks; each converge checks it. Reading, changing and deleting
  still work. A Google Calendar tool it does not know is refused: read what it does, then add it to `ALLOWED`. Another
  calendar app's connector is not covered.
- **Dumps, restore and deleting a person's memory** are the memory guest's (`memory-host.md`).

## The agent VM

Hermes's settings are written to its *managed scope* (`/etc/hermes/config.yaml` in the container, read-only, from
`/etc/hermes-managed/` on the VM): each key there wins over Hermes's own `config.yaml`, its environment and `hermes config set`, so the
agent cannot change them. What the role fixes:

| Setting | Value | Why |
|---|---|---|
| model, every auxiliary task, cron | the local model on the LLM guest, no fallback provider | nothing leaves for a cloud model unless a person switches a chat session with `/model` |
| terminal | Docker backend, the pinned sandbox image, no network, nothing mounted or persisted | commands the agent runs see no secret, no LAN and no internet |
| approvals | manual; denied when nobody is there (cron, unattended) | a person approves each command in Discord |
| skills | `write_approval: true`, no bundled skills | every skill the agent writes waits for `/skills approve`; the role fails on a skill the inventory does not list |
| toolsets off | `browser`, `cronjob`, `vision` | the agent does not schedule itself or drive a browser |
| Discord | `allow_from` the listed user IDs, mention required, strangers ignored | only the owner's account is answered |
| API server, web app | off; no published port | nothing listens |
| MCP servers | each with OAuth and a fixed tool list (`tools.include`) | a server that grows a tool does not hand it to the agent |

Inventory (group `agents`, and `guests`) and the guest's secrets file (`secrets: node` on the guest; the owner creates
`secrets/nodes/<site>/guests/<guest>.sops.yaml` with `sops`, never CI):

```yaml
agents:
  hosts:
    hermes:
      tailnet_host_tag: tag:agent
      agent_llm_host: llm
      agent_model: "some-model:9b"
      agent_discord_allowed_users: ["<a Discord user ID>"]
      agent_discord_home_channel: "<a Discord channel ID>"
      # Optional. Channels answered without a mention; a mention needed in threads too; no thread opened on a mention.
      agent_discord_free_response_channels: ["<a Discord channel ID>"]
      agent_discord_thread_require_mention: true
      agent_discord_auto_thread: false
      agent_mcp_servers:
        - name: staging
          url: https://app-staging.example.com/agent/mcp
          client_id: app-staging-mcp-agent
          redirect_port: 8765
          scope: "app.read offline_access"
          tools_include: [list_accounts, get_positions]
```

```yaml
hermes_discord_bot_token: …
hermes_openrouter_api_key: …    # used only by a session a person switches with /model
```

The VM needs `options.agent: true` (the host reads its verdict through the guest agent), `backup: daily` with one job that covers it,
and the same contained keys as above. Order: **add-guest**, the **guest** play, **agent-host**.

`agent_container_memory_mib` (optional) sets the memory limit of a tool server's container, `tool-<name>` for each of
`agent_tool_servers`, in whole MiB. A container it does not name keeps the role's limit (256). Another name (`hermes` too) or a
value that is no whole number fails **agent-host** before it changes the role's files. A changed limit restarts the project.

```yaml
      agent_container_memory_mib: {tool-weather: 128}
```

### Signing an MCP server in (once per server, by a person)

The first run leaves the probe at `mcp-auth-<name>` until someone signs in as the account the agent should act as. The redirect goes
to the VM's loopback, so forward it over SSH from your own machine:

```sh
ssh -L 8765:127.0.0.1:8765 ops_admin@hermes.ts.example.com
sudo docker exec -it hermes hermes mcp login staging     # open the URL it prints in your browser, sign in
sudo docker exec hermes hermes mcp test staging; echo $?  # 0
```

The identity provider's client for it is a public `mcp` client whose `redirect_uris` is exactly `http://127.0.0.1:<redirect_port>/callback`.
The token is kept in Hermes's home on the VM (`/opt/data/mcp-tokens/`, in the daily backup) and refreshed by Hermes.

## A VM whose service another repository deploys

Group `service_vms` (and `guests`) of the inventory, converged by `playbooks/service-vm.yml`: users, sshd, Tailscale, Docker, the
Beszel agent, the egress table, swap and the probe. The service's own repository deploys the rest over SSH as `deploy`.

- `deploy_keys` on the guest in `nodes/<site>.yml` (only with `secrets: node`): the public keys `deploy` accepts beside the node's.
- `contained_guest_swap_mib` in the inventory: compressed swap in the VM's own RAM.
- `contained_guest_probe_fragments: [<name>]`: the probe also runs the checks of `/etc/homelab/probe.d/<name>.json`, which the
  service's deploy writes. Without that file the probe says `probe-config`, so deploy the service first.

## Hermes's own settings file

Hermes and its agent write `/opt/data/config.yaml` (the keys the role pins are in `/etc/hermes-managed/config.yaml`, which they cannot write).
A write that leaves it unparseable stops every turn, so `hermes-config-guard` runs with the probe every two minutes and before Hermes starts:
a file that parses is copied to `/var/lib/homelab/hermes-config` (root only, the last five), and a broken one is put aside there and
replaced by the newest copy that parses. Each replacement is one line in `journalctl -t hermes-config-guard`.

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
| `mcp-auth-<name>` | Hermes cannot use that MCP server's token; causes listed below this one are not shown while it stands | sign in again (above) |
| `memory-unreachable` | the memory guest's API does not answer from the agent VM | the memory guest's own monitor; the policy's grant on 8000 |
| `honcho-db`, `honcho-api`, `honcho-deriver` | on a memory guest: a container of the project is not running or does not answer | `systemctl status memory`; `docker logs memory-api` |
| `honcho-queue` | on a memory guest: a message has waited more than 30 minutes for the deriver | `docker logs memory-deriver`; is the model on `llm` answering |
| `memory-dump-stale` | on a memory guest: no dump of the database in 26 hours | `systemctl status memory-dump.service` |
| `probe-config` | `/etc/homelab/probe.json`, or a file of `probe.d` it names, is missing or no JSON mapping | run **service-vm**, or the service's own deploy |
| `lan-drift` | the LAN interface holds an address other than `lan_address` | the router's reservation |
| `egress-table` | table `inet homelab` is not loaded | `systemctl status homelab-egress` |
| `job-cloud-pin` | a scheduled job names a provider, model or endpoint other than the local one | `/opt/data/cron/jobs.json` |
| `mcp-tools-drift` | the managed settings on the VM are not what the last run rendered | run **agent-host** |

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

Then, on the agent VM, the sandbox has no network at all: ask the agent in Discord to run `curl https://example.com` and approve it;
it fails to resolve.

## Updating

**llm-host** / **agent-host** with `mode: update` upgrades Debian packages with the pins held and never reboots. Ollama, Mesa, Hermes
and its sandbox image move only by a pin change in this repository's `pins.yml` (a release) and a model only by its digest in the
inventory.
