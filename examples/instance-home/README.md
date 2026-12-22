# The example instance with home peers

<!-- platform-example -->

The platform's `examples/instance` plus the home-facing features switched on: the `database` and `apps` host groups, the
home tags in the policy, the app sites, OIDC clients and SSO groups, `edge_monitors` (probes and heartbeats),
`backup_remote_enabled` and `pgbackrest_repo_enabled`, and the DB heartbeat's values (`db_heartbeat_*`). This repository's
CI runs the platform's home-bound suites on it, from a platform checkout beside this one, with
`PLATFORM_EXTERNAL_EXAMPLE` naming this directory; the marker above is what lets the platform accept it.

`nodes/example.yml` is a site file (`schemas/site.schema.json`), which compat-check and the home tests read.
`.github/workflows/ci.yml` is the instance's caller of the platform, pinned at `compat.yml`'s `ci_platform_sha`: this
repository's CI runs `home-check.yml` on it, and GitHub runs no workflow from this directory. The example
is in the node layout `docs/runbooks/proxmox-nodes.md` describes for a real site, as site `example` on host `pve`: the
`proxmox_hosts` and `guests` groups, the node's two rules in `.sops.yaml`, `sops_owner_recipient`, `secrets/nodes/example/`,
`tag:example` and `tag:ci-example` in the policy with their grants, and `scratch`, a guest set `state: up` that is
`configure: false` (Terraform only). One part is left out: the heartbeat monitor has no `site`, so its token stays in
`home.sops.yaml` and there is no `secrets/nodes/example/heartbeat.sops.yaml`, because the platform's `init-secrets-test.py`
at `compat.yml`'s `ci_platform` runs on this example and expects no node-owned heartbeat in it. For the same reason it holds no Beszel pair: in a real instance that node file also holds pve's `beszel_token_pve` and `beszel_fingerprint_pve`.

Every value is invented, as there. `secrets/` is encrypted to the platform's committed test key,
`examples/instance/secrets/test-age-key.txt` in the platform (its `examples/instance/secrets/TEST-KEY.md`); this directory
holds no private key. The platform's `scripts/example-secrets.py --home` regenerates its secrets, but for
`secrets/nodes/example/`, when this directory sits at the platform's `examples/instance-home`. Keep its inventory in step
with the platform's example: the only differences are the home entries.

`secrets/nodes/example/` is encrypted to the owner's key (`sops_owner_recipient`, the first admin key) and the node's (the
site file's `ssh_public_key`), public keys with no private half: nothing opens `ci-authkey.sops.yaml`, a fake key written
with `sops encrypt`.
