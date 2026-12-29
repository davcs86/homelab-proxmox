# Memory guest (`tag:memory`)

A Debian 13 VM running Honcho in Docker: the memory other guests and tools read and write (`playbooks/memory.yml`, role
`memory_host`). Paths are the instance's (the config repository's) unless they say otherwise; every value below is invented.

| Listens | Reached by |
|---|---|
| Honcho's API on its tailnet address, port 8000, plain HTTP | the tags the policy grants 8000 (the agent VM), CI on 22 |

The port is published by Docker, so it is forwarded: the guest's own table drops whatever the LAN interface starts towards a
container, and the node's firewall file drops everything the LAN sends the guest. `/health`, `/metrics`, `/deriver/metrics`
(queue counts of every workspace) and Honcho's API pages answer without a key: grant 8000 only to consumers.

- **One Compose project, `memory`:** Honcho's API and deriver, Postgres 15 with pgvector, and an Ollama container that only
  makes embeddings, on CPU. The deriver's model calls go to the LLM guest; nothing leaves for a cloud model.
- **The embedding model is a pin** (`pins.yml`, by digest): the database's vectors are that model's, and a converge fails
  on another. A new model means a new database.
- **Workspaces share nothing.** `memory_workspaces` lists them. A person is a separate peer in each, and Honcho refuses a
  workspace's key on another's routes. A converge creates each and tries its key on two routes under another name, one
  of each way Honcho checks a key; it does not try every route.
- **A name taken out of `memory_workspaces`** only stops `memory-key` printing keys for it. Its data and the keys already
  printed stay good: delete the workspace with Honcho's API first, and replace the signing secret to end its keys.
- **Under that boundary everything is shared:** one database, one dump, one deriver, and one signing secret that opens
  every workspace. The secret stays in the guest's secrets file and on the guest; no consumer is given it.
- **A key cannot be revoked alone.** Honcho keeps no list of keys: replacing `memory_jwt_secret` ends every key
  (§ Replacing the signing secret).

## Build one

Site file (the guest), then inventory and the guest's secrets file (`secrets: node`; the owner creates
`secrets/nodes/<site>/guests/<guest>.sops.yaml` with `sops`, never CI). Contained, as the LLM guest and the agent VM
(`llm-and-agent.md`).

```yaml
- name: honcho
  kind: vm
  vmid: 122
  secrets: node
  heartbeat_endpoint: home_guest-honcho
  heartbeat_probe: true
  template: tpl-debian13
  cores: 2
  memory: 2048
  disks: [{storage: local-zfs, size: 24, interface: scsi0}]
  network: [{bridge: vmbr0, mac: "BC:24:11:00:00:7A"}]
  nameserver: 192.0.2.1
  contained: true
  lan_address: 192.0.2.52
  backup: daily
  options: {agent: true}
```

```yaml
memories:
  hosts:
    honcho:
      tailnet_host_tag: tag:memory
      memory_llm_host: llm
      memory_model: "some-model:9b"       # one of llm's llm_models
      memory_workspaces: [household]
      memory_swap_mib: 1024               # optional: compressed swap in the VM's own RAM (zram)
```

```yaml
memory_db_password: …     # each 32 or more of letters, digits, - and _: openssl rand -hex 32
memory_jwt_secret: …
```

The policy: the consumers' tags reach `tag:memory` on 8000, `tag:memory` reaches the LLM guest's tag on 11434, the edge
reaches it on 45876 (Beszel), and the site's CI tag on 22. Order: **add-guest** (which runs the `guest` and `memory` plays), then
**proxmox-host** `converge`: until it runs, the node neither pushes the guest's heartbeat nor makes its nightly backup.

`memory_container_memory_mib` (optional) sets a container's memory limit in whole MiB: `memory-database`, `memory-embed`,
`memory-api`, `memory-deriver` (384, 768, 512, 512 without it; the database's `shared_buffers` is a quarter of its limit).
The limits are ceilings and may add up to more than the VM's memory: `memory_swap_mib` is what a burst then goes to.

## A consumer

1. Add its workspace to `memory_workspaces` if it is new, and run **guest** (with the memory guest's name).
2. On the guest, as root: `memory-key <workspace>`. It prints a key for that workspace alone.
3. Put the key in the consumer's own secrets file, in the repository that deploys it, and run that deploy. The consumer names the
   guest, never its address: given an IP, Honcho's Hermes plugin sends no key.

## Dumps and restore

`memory-dump.timer` writes `/var/lib/homelab/memory-dumps/honcho-<time>.dump` nightly and keeps 7; the VM's own backup
carries them. Restore, on the guest, with every consumer stopped (for Hermes, `systemctl stop hermes` on its VM). The first
line reads the dump through and must succeed before anything is removed. Only the database runs while the dump goes
in, and a restore that fails leaves it empty and says so:

```sh
docker exec -i memory-database pg_restore -l < <dump> > /dev/null
systemctl stop memory
docker volume rm memory_pgdata
docker compose -f /opt/memory/compose.yaml up -d --wait database
docker exec -i memory-database pg_restore -U postgres -d postgres --exit-on-error --single-transaction < <dump>
systemctl start memory
```

`memory.service` then runs Honcho's migrations over the restored data and starts the API and the deriver.

## Replacing the signing secret

It ends every key at once, so it is done with every consumer in hand:

1. A new `memory_jwt_secret` in the guest's secrets file, then **guest** (with the memory guest's name).
2. For each consumer: `memory-key <workspace>`, the new key in its secrets file, and its own deploy.

Between the two steps a consumer's calls are refused. `memory-unreachable` on an agent VM does not show that: it reads
a route that needs no key.

`memory_db_password` is read by Postgres only when the volume is first made: a new value there stops Honcho. Change it
in the database first (`ALTER ROLE postgres PASSWORD ...` in `memory-database`), then in the secrets file.

## Causes on its monitor

`ollama` (the LLM guest does not answer from here: nothing is derived), `honcho-db`, `honcho-api`, `honcho-deriver`,
`honcho-queue`, `memory-dump-stale`, `lan-drift`, `egress-table`: the table in `llm-and-agent.md`. A workspace is deleted with Honcho's API and its own key, once its sessions are deleted. Honcho has
no route that deletes a person: their sessions and conclusions can be deleted, the peer stays.
