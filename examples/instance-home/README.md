# The example instance with home peers

<!-- platform-example -->

The platform's `examples/instance` plus the home-facing features switched on: the `database` and `apps` host groups, the
home tags in the policy, the app sites, OIDC clients and SSO groups, `edge_monitors` (probes and heartbeats),
`backup_remote_enabled` and `pgbackrest_repo_enabled`, and the DB heartbeat's values (`db_heartbeat_*`). This repository's
CI runs the platform's home-bound suites on it, from a platform checkout beside this one, with
`PLATFORM_EXTERNAL_EXAMPLE` naming this directory; the marker above is what lets the platform accept it.

`nodes/example.yml` is a site file (`schemas/site.schema.json`), which compat-check and the home tests read. The node
layout is not in the example yet: it holds no `proxmox_hosts` or `guests` group, `secrets/nodes/`, node rule in `.sops.yaml`
or node tag, and the tests that need some of them add them to a copy. `docs/runbooks/proxmox-nodes.md` describes that
layout for a real site.

Every value is invented, as there. `secrets/` is encrypted to the platform's committed test key,
`examples/instance/secrets/test-age-key.txt` in the platform (its `examples/instance/secrets/TEST-KEY.md`); this directory
holds no private key. The platform's `scripts/example-secrets.py --home` regenerates its secrets when this directory sits
at the platform's `examples/instance-home`. Keep its inventory in step with the platform's example: the only differences
are the home entries.
