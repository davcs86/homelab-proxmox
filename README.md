# homelab-proxmox

**[How this is built](../../../homelab-platform/blob/main/docs/how-this-is-built.md)**: how one person runs this with AI agents,
including the review that found this repository's first plan wrong before it touched a server.

The home side of the homelab platform: the Terraform module that creates and adopts a Proxmox site's guests
(`terraform/`) and the site-file schema (`schemas/site.schema.json`); Ansible roles and playbooks for the Proxmox hosts
(`pve_host`), every configured guest (`guest`) and the guests a node runs (`db_host`, the database host; `app_host`,
Compose app VMs; `llm_host`, local models; `memory_host`, the memory AI agents share; `print_host`, the print server;
`contained_guest`, a guest kept off the home network); the reusable workflows a config repository calls (`home-*.yml`), the app deploy template
(`templates/app-deploy/`), and an example instance (`examples/instance-home/`). It holds code only: no
instance, no secret, no owner value. The shared roles (`tailnet_host`, `secrets_load`, `docker`, …), the scripts and the
instance checks are the platform's (`<github-owner>/homelab-platform`); nothing here copies them.

LICENSE names the copyright holder and is the one file owner-string scans of this repository skip (owner's decision,
2026-12-09); nothing else may carry an owner value.

## Three trees

Every home workflow and this repository's CI work from three checkouts side by side:

| Path | What | At |
|---|---|---|
| `.` (the workspace) | the caller's config repository: the instance | the calling commit (`checkout: sha`, the default) or the newest `main` (`checkout: main`) |
| `home/` | this repository | the commit the caller's `uses:` names |
| `platform/` | the platform | `platform_ref`, the commit the caller's platform workflows pin |

The playbooks import `../../platform/playbooks/instance-check.yml`; the workflows run `ansible-playbook` from `platform/`
with `ANSIBLE_ROLES_PATH=roles:../home/roles` and pass the platform's `playbooks/group_vars/all/versions.yml` and
`instance.yml` with `-e`. This repository's own pins are in `playbooks/group_vars/all/pins.yml`, each with its reason.

Two steps every such job repeats are composite actions here, used from `home/` once it is checked out:
`.github/actions/platform-pin` (only `owner/name` and a full commit SHA reach the platform's checkout) and
`.github/actions/credentials` (the job's SSH key and SOPS key, which the job passes, to files only the runner's user reads).
The Terraform jobs of `home-proxmox-plan.yml` and `home-proxmox-apply.yml` share three more: `site-hosts` (the site's
hosts and the one Terraform runs on), `tailnet-join` (the runner joins the tailnet and writes the hosts' addresses) and
`imports-hold-root-only` (each guest a plan imports already holds its root-only settings).

## Calling a workflow

```yaml
jobs:
  db-host:
    uses: <github-owner>/homelab-proxmox/.github/workflows/home-play.yml@<full commit SHA> # vX.Y.Z
    with:
      platform_repository: <github-owner>/homelab-platform
      platform_ref: <the commit your platform callers pin>
      mode: check   # or converge, or update (packages upgraded, pins held, no reboot)
      playbook: db
      address_variable: db_tailnet_address
      host_group: database
      timeout_minutes: 45
    secrets: inherit
```

`home-guest.yml` is the caller's way to a guest: given `site`, `guest` and `mode`, it reads which plays the guest's
inventory groups give it (`scripts/guest-facts.py`'s `PLAYS`, the one table of group, play and what `home-play.yml` is
called with) and runs the `guest` play, then the rest. A new guest is a site-file entry and an inventory host; a new
kind of guest is a playbook and a row of that table. A guest of group `backups` is run through `home-backup-host.yml`.
A guest whose service has a repository of its own names it in the inventory, as the host's `guest_code` (`repository`,
`ref`: a full commit SHA, `playbook`); that play runs last, as `home-play.yml` runs a `code_repository`.

`home-play.yml` runs one guest play, `playbooks/<playbook>.yml`: `app`, `db`, `guest` (any guest of group
`guests`: users, sshd, pinned Tailscale), `llm`, `memory`, `print` or `service-vm`. Each but `db` takes `host`, and only `playbook`
besides: `app` adds `address_variable: app_tailnet_address`; `address_variable` is otherwise `ansible_host`, `host_group`
empty (`host` is required) and `timeout_minutes` 30. Its first job, with no environment and no secret, checks these
inputs. `db` is called with `address_variable: db_tailnet_address`, `host_group: database` and `timeout_minutes: 45`.
A guest whose site file says `secrets: node` is configured with `environment: proxmox-<site>` and `site`: the
node's key and its `tag:ci-<site>` key, never the deploy key. add-guest calls `home-guest-facts.yml` (no secret) for what
it needs about a guest, and `home-proxmox-apply.yml` with `first_contact: true`, which runs `scripts/first-contact.sh`
into the new guest from its node (user `deploy`, the tailnet join with the key on stdin) and outputs its host key.
A guest's service can live in a repository of its own, of the same owner: `code_repository` (`owner/name`, public) and
`code_ref` (a full commit SHA) make the run take `playbooks/<playbook>.yml` and its roles from there. That repository holds
no key, no environment and no setting: every deploy stays the caller's. [`homelab-guest-hermes`](../../../homelab-guest-hermes) is one.
The platform's `check-instance` requires every home caller to pass
`platform_repository` and `platform_ref` equal to the platform callers' pin.

One run at a time per host: a `production` run's job is in the concurrency group `home-host/<host>` (with `host_group`
and no `host`, as the database play: `home-host/database`, which queues with no run that names the database host: pass `host` to queue with
them), whichever caller started it, and a `proxmox-<site>` run's in `proxmox-<site>`.
GitHub keeps one waiting run per group, so a third replaces the second. A caller's own workflow-level `concurrency` group
must never be one of these names: the same group on a caller and on the job it calls never starts.

Every workflow here that reads a secret (all but `home-check.yml` and `home-guest-facts.yml`) takes `allowed_refs`,
default `refs/heads/main`: shell glob patterns separated by spaces, one of which the caller's `github.ref` must match
(`refs/heads/main refs/heads/release/?*`). The check is the first step of the workflow's first job, which has no
environment and no secret and which every other job needs: a run from any other ref, an empty ref or an empty list
ends there. Only whitespace separates patterns. It stops a mistaken dispatch; a branch that edits its caller's pin or
this input is not stopped by it.

A site's own jobs take `site` and run in its environment `proxmox-<site>` (it scopes `NODE_SSH_KEY` and
`SOPS_AGE_SSH_PRIVATE_KEY`; its approval is not relied on), joined to the tailnet as `tag:ci-<site>`:
`home-proxmox-plan.yml` (what an apply would do), `home-proxmox-apply.yml` (two runs: without `plan_sha256`, retire and a
gated plan whose SHA-256 the summary names; with it typed, the apply of that plan; `target_guest` and `first_contact` for
add-guest), `home-proxmox-host.yml` (`mode` `check` or `converge`; a converge needs `confirm`, the site's name) and
`home-proxmox-upgrade.yml` (the host's packages; `confirm`, `kernel`). Each checks the site files
(`compat-check.py --sites`) before it reads a secret, and shows what a host printed only once the log guard passed it.
A new node, its manual steps and the host's upgrades: `docs/runbooks/proxmox-nodes.md` (the order and its pitfalls:
`docs/runbooks/new-node-checklist.md`). First builds:
`docs/runbooks/db-host.md`, `docs/runbooks/deploy-compose-app.md`, `docs/runbooks/llm-and-agent.md`,
`docs/runbooks/print-host.md`, `docs/runbooks/memory-host.md`; what runs where at home: `docs/runbooks/home-side.md`.

## Versions

`compat.yml` names the platform releases this repository works with (`platform:`) and the one its CI runs against
(`ci_platform`, at the commit `ci_platform_sha`). `platform-drift` runs weekly and is not a required check: it calls
`ci.yml` with the commit of the newest platform release inside `platform:` (read from that release's tag; nothing runs
while that release is `ci_platform`), which runs every job that uses the platform at that commit, reading only, and fails
when one breaks; and it opens an issue when the platform has a release newer than `ci_platform`.

Releases are made only by the `release` workflow (Actions → release → Run workflow: `bump` `patch` or `minor` raises the
newest tag, a typed `version` `X.Y.Z` is used instead), which tags a `main` whose CI Gate is green and publishes the
release. Its notes start with the `## Operator actions` section of each pull request the release holds (what whoever pins
the release must do; `None` or no section adds nothing), above GitHub's generated notes. Its `pin` job then dispatches `bump-proxmox.yml` on `main` of
the instance repository with `tag: vX.Y.Z`, so the pin PR opens by itself. The instance (`owner/name`) and a fine-grained
token for it (Actions: read and write, that repository only) are the secrets `INSTANCE_REPOSITORY` and
`INSTANCE_DISPATCH_TOKEN` of the `release` environment, which only `main` may use: this repository's logs are public, and
a secret is masked in them. Without `INSTANCE_REPOSITORY` the job says so and passes; a dispatch that fails leaves the
release published and the run red.

A config repository's CI calls `home-check.yml` (inputs `platform_repository`, `platform_ref`, and `instance_path` when the
instance is not the repository's root; no secret). It reads the callers in the instance's `.github/workflows` and runs
`scripts/compat-check.py`: the platform checkout must be at the config's platform pin, whose `# vX.Y.Z` comment (the one
the bump workflows write) must be the pinned commit's tag and inside `platform:`. `nodes/` may hold only `<site>.yml`
files, each valid against `schemas/site.schema.json` (example: `examples/instance-home/nodes/example.yml`) and consistent:
unique guest names and VMIDs, members and `state_host`, and every template and image a guest or template names. A guest
Terraform creates (not adopted, retired or unmanaged) names its `template` and its `cores`, `memory`, `disks`, `network`,
`options`. `options` holds, in Proxmox config names, every setting the provider would otherwise default: every managed
LXC states `unprivileged` (changing it replaces the container), a created one also `swap`; a created VM states `cpu`,
`agent` (`true`: first contact runs `qm guest exec`), `scsihw`, `ostype`, `serial0` and `vga`. An adopted guest may omit
the rest; Terraform then leaves them unset, and any whose live value is not the provider's default shows as a diff.
Every disk's `storage` is a Proxmox storage ID (the `pve-storage-id` format), never a host path.
Host paths come only from the site's `data_roots`: absolute, normalised directories that are neither `/` nor one of the
schema's `path_floor` (`/root`, `/etc`, `/usr`, `/boot`, `/home`, `/var/lib/pve-cluster`, `/var/lib/vz` and others),
under one, or an ancestor of one (`/var`, `/var/lib`). A `dir`
storage's `path` and an LXC `bind:<host>:<guest>` host path must be one of `data_roots` or under it, and an `nfs`
storage's `path` is absent or `/mnt/pve/<its id>`; compat-check and `pve_host`'s preflight both refuse anything else.
Storage types are `dir`, `nfs` and `zfspool`, each with the options the schema lists.

A config repository's `bump-proxmox` calls `home-bump-proxmox.yml` (inputs `platform_repository`, `platform_ref`, `tag`; on
`main` only, in the `platform-bump` environment with `PLATFORM_BUMP_TOKEN`, which may push workflow files). It opens one PR
on `bump/proxmox` moving every home caller to the newest release (the owner's own releases wait out no cooldown), or to
the release `tag` names (the caller takes `tag` as a `workflow_dispatch` input and passes it on: a release here dispatches it),
each line keeping its `@<sha> # vX.Y.Z` shape. When that release's `compat.yml` excludes the config's platform pin, the
same PR moves every platform caller and every home caller's `platform_ref:` to the newest platform release in that range
(as `bump-platform` would; a `tag` names the home release only), and closes an open `bump-platform`
PR whose release it pins or passes; a newer one stays open.
With no such platform release, the release waits and nothing is proposed. A PR closed without merging is not proposed again.

## Tests

CI (`.github/workflows/ci.yml`) checks the platform out at `ci_platform_sha` beside this repository and runs, besides
yamllint, ansible-lint and shellcheck, this repository's tests (`scripts/*-test.*`) and the platform's home-bound suites on
`examples/instance-home`, with `PLATFORM_EXTERNAL_EXAMPLE=../home/examples/instance-home`, plus the platform's
`history-scan.sh` on this tree. Its `home-check` job calls `home-check.yml` as a config repository does, on the example,
whose caller (`examples/instance-home/.github/workflows/ci.yml`) pins the platform at `ci_platform_sha`: move the two
together. `scripts/example-shared-test.py` holds the example's files that are the platform's example's own data equal to
them at that commit, and names the ones that are this example's. `scripts/root-access-static-test.py` needs `requirements.txt` (python-hcl2) besides the platform's. In
`terraform/`, with the Terraform `pins.yml` pins (zip checked by SHA-256): `terraform fmt -check -recursive`,
`init -backend=false`, `validate`, `test` (a mock provider) and `python3 ../scripts/nic-firewall-test.py` (the real
provider, offline). Locally, put a platform checkout at `../platform` and run the same commands.

One run per change: `ci.yml`'s `verdict` job calls the platform's `scripts/ci-verdict.sh` from that checkout. A push to
`main` whose tree the merged pull request's own green run recorded (artifact `ci-green-<tree>`, 30 days) runs only `pin`,
`verdict` and `CI Gate`. A change to `docs/`, `README.md` and `CLAUDE.md` only runs `lint`, `unit` and `history-scan`, which
read them; the example's own `docs/` and `README.md` are not in that set (the platform's checks read them). `CI Gate`
takes a skipped job as passed only when `verdict` said not to run it, and records the tree only after a run of every job.
A dispatched run and a `platform-drift` run always run everything; a `platform-drift` run is at another platform, so it
believes no record and writes none.
