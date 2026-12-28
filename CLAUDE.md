## How to Act

Read this first — it governs *how* you work here; everything below is the *what* you work with.

1. **Don't assume — ask, and surface tradeoffs.** Before acting, list every assumption you are making on your own —
   scope, interpretation, defaults, a choice between options — each with its basis, or say "none". On ambiguity, a
   missing detail, or a design fork, stop and raise it. *Red flag:* "it's obvious" / "too small to ask".
2. **Write the minimum that solves the stated problem.** Nothing speculative. *Red flag:* "might need it later".
3. **Touch only what the task requires.** Surgical, auditable diffs. *Red flag:* "cleaner if I also…" — propose it.
4. **Define success up front, then loop until verified.** Claim done only with the check's output from this session.
   *Red flag:* "should work", "looks right".

# homelab-proxmox — CLAUDE.md

The home side of the platform: guest roles and playbooks, the `home-*.yml` reusable workflows, the app deploy template
and `examples/instance-home`. Human overview and the three-tree layout: `README.md`.

## Rules

1. **No owner value, in the tree or in history.** No real domain, user, device, address, key or ID: examples use the
   example instance's invented values. CI runs the platform's `history-scan.sh` on the tree; the owner's strings are
   checked from the config repository's CI.
2. **No copy of platform code.** Shared roles, scripts and checks come from the platform checkout beside this one
   (`../platform`); tests import from there. A change the platform needs is made in the platform.
3. **One platform version on both sides.** Every `home-*.yml` takes `platform_repository` and `platform_ref`; no workflow
   here `uses:` a platform workflow. CI runs `compat.yml`'s `ci_platform_sha`, inside its `platform:` range.
4. **Pin everything** in `playbooks/group_vars/all/pins.yml`, each pin with its reason; actions by commit SHA. Never invent
   a version, checksum or SHA.
5. **No secret in the repo, a log or a commit;** every task that handles one sets `no_log: true`.
6. **Comments state constraints only, ≤ 2 lines.**
7. **Check mode changes nothing:** only the probes `scripts/home-callers-test.py` lists run for real under `--check`.

## Commands

From a workspace holding this repository as `home/` and the platform at `ci_platform_sha` as `platform/` (the CI layout):
`python3 home/scripts/<name>-test.py`, `home/scripts/app-deploy-test.sh` (CI's `unit` job), and `home/scripts/lint.sh`,
which is all CI's `lint` job runs: yamllint, ansible-lint, each playbook's syntax check, shellcheck and actionlint, every
one to its end. It needs the platform's collections (`scripts/install-collections.sh` in `platform/`). The platform's
suites on the example: `.github/workflows/ci.yml`.

## Context Guide

| Task | Read |
|---|---|
| Build or change the DB host | `docs/runbooks/db-host.md`, `playbooks/db.yml`, `roles/db_host/` |
| Deploy a Compose app; build or change an app VM | `docs/runbooks/deploy-compose-app.md`, `templates/app-deploy/`, `playbooks/app.yml` |
| What runs where at home | `docs/runbooks/home-side.md` |
| A local LLM guest, a VM whose service has its own repository, a contained guest, the memory budget | `docs/runbooks/llm-and-agent.md`, `playbooks/llm.yml`, `playbooks/service-vm.yml`, `roles/contained_guest/` |
| The memory guest (Honcho); a workspace, a consumer's key, restore, moving it off an agent VM | `docs/runbooks/memory-host.md`, `playbooks/memory.yml`, `roles/memory_host/` |
| The print server; add or remove a printer | `docs/runbooks/print-host.md`, `playbooks/print.yml`, `roles/print_host/` |
| Set up, operate or upgrade a Proxmox node; adopt or add guests | `docs/runbooks/proxmox-nodes.md` |
| Releases, compatibility with the platform | `README.md` § Versions, `compat.yml` |
