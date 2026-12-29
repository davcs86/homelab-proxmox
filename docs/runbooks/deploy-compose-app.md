# Deploy a Docker Compose app to the homelab

Template: `templates/app-deploy/` (`deploy.yml`, `app-deploy.sh`, `compose.example.yml`); test: `scripts/app-deploy-test.sh`. Works for xstockstrat and any other Compose app.

```
push / dispatch → build job: docker build → push to GHCR → image digest
                → deploy job: pinned tailscale → join tailnet as ephemeral tag:ci node
                              → ssh app@VM (forced command = app-deploy.sh): put compose.yml, put .env, deploy
                              → VM: pull by digest → up --wait → healthy: prune old releases (keep 5) and every image the newest 2 releases, current and previous do not name (`image_keep`) / unhealthy: roll back
```

The deploy key can run only `put`, `deploy`, `rollback` and `status` for one app directory. The VM never keeps registry
credentials, and the digest in `.env` is the exact image that was built.

## 0. Open items before the first deploy

- [x] Staging SSH grant for `tag:ci` (section 2, first bullet).
- [ ] Reusable `tag:ci` key stored as `TS_AUTHKEY` and `TS_AUTHKEY_EXPIRES` in the app repo (section 2, second bullet).
- [ ] Each target VM prepared (section 1) and the app repo configured (sections 3 and 4).
- [ ] Optional: a 1Password vault, items and service account per app and environment (section 3.1). Until then the GitHub secrets are used.

`deploy.yml` has not run yet; expect to fix small things on the first staging run, and strike the items above as they are done.

## 1. One-time VM prep

The gate user is **`app`**: its key is forced to the gate script. `deploy` stays Ansible's automation user, as on the edge and the
database host.

### 1.1 VMs in the instance's inventory (group `apps`; the example's: `app-staging`, `app`)

The **guest** workflow converges them (`playbooks/app.yml`): the `deploy` and admin users, hardened sshd, pinned Tailscale,
Docker at the edge's releases (Debian 13 builds, `docker_packages_debian13`), the `app` user, `/opt/<app_project>/releases`, the gate
script and its forced-command key, then checks: compose ≥ 2.17.0, `app` reaches Docker, the gate runs with the pinned arguments,
and the database host answers on 5432 and 6432. Re-run it after every change to `app-deploy.sh`.

1. **Gate key.** On your laptop: `ssh-keygen -t ed25519 -N '' -C gha-deploy-app-<env> -f gate-<env>`. The private half
   becomes the app repo's `DEPLOY_SSH_KEY` for that environment (section 3); delete the local copy afterwards. Add the public half
   to SOPS in a PR (CI fails until both environments' keys are there):
   `sops set secrets/home.sops.yaml '["app_gate_app_<env>_public_key"]' "\"$(cat gate-<env>.pub)\""`.
2. **VM.** On the PVE host: `python3 pve-setup.py vm-template` once (a Debian 13 `genericcloud` image and its published SHA-256,
   cloud-init user of your choice, your key), then `vm-create`: name `app-staging` (or `app`), **4** cores,
   **8192** MiB, disk **40G**, start at boot. The template's CPU type must be `host` (`qm config <id> | grep ^cpu`): the `kvm64`
   default lacks x86-64-v2, and software built for it (NumPy 2.4, for one) will not import. For a template or VM made without it:
   `qm set <id> --cpu host`, then `qm shutdown <id> && qm start <id>` (a guest reboot does not apply it).
3. **Host key.** The playbook pins it under the VM's name in the instance's `inventory/known_hosts`. Read it on the VM's console
   (`qm terminal <id>`): `cat /etc/ssh/ssh_host_ed25519_key.pub` and `ssh-keygen -lf` of it; add the line
   `app-staging <key>` to `known_hosts` in a PR.
4. **Bootstrap** (once, from an admin machine with the SOPS key, over the LAN): mint a one-hour key with
   `--tags tag:app-staging` (or `tag:app`) (the platform's `docs/runbooks/tailnet-devices.md`), then, from the config
   repository's checkout with this repository as `home/` and the platform at its pinned commit as `platform/` inside it:
   ```sh
   export APP_TAILSCALE_AUTHKEY=<the key>
   cd platform && export PLATFORM_INSTANCE_DIR=.. && . scripts/instance.sh
   ANSIBLE_ROLES_PATH=roles:../home/roles ansible-playbook ../home/playbooks/app.yml --limit app-staging \
     -e @playbooks/group_vars/all/versions.yml -e @playbooks/group_vars/all/instance.yml \
     -e app_stage=bootstrap -e ansible_user=<cloud-init user> -e ansible_host=<LAN IP>
   ```
   Check **node-admin → list-devices**: the node carries its tag. Then run **guest** for the database host, which writes the VM's `hostssl` line.
5. **Converge.** **node-admin → mint-ci-key** (24 h), then, in the config repository, **Actions → guest** with the VM's name and
   mode `check` (changes nothing), then mode `converge`.
6. **`DEPLOY_KNOWN_HOSTS`** for the app repo: the same line as step 3 with the name the app repo pins (`DEPLOY_HOST`).

### 1.2 Any other VM (by hand, as an admin over the tailnet)

1. Docker Engine and the compose plugin installed (same releases as the edge, see the platform's `versions.yml`).
2. `sudo useradd -m -s /bin/bash app && sudo usermod -aG docker app`. Docker-group membership is root-equivalent on this VM, which is why the key is forced to the gate script and the VM should run only this app.
3. `sudo install -d -o app -g app -m 0750 /opt/<app>/releases`
4. `sudo install -m 0755 templates/app-deploy/app-deploy.sh /usr/local/bin/app-deploy`. Re-install it by hand when the script changes; the deploy key cannot.
5. Generate a key pair for this app and pin it (public half only on the VM), in `/home/app/.ssh/authorized_keys`:
   `restrict,command="/usr/local/bin/app-deploy /opt/<app> <app> [wait seconds]" ssh-ed25519 <public key> gha-deploy-<app>`.
   The optional third argument is how long `up --wait` may take (30–900, default 120); the deploy key cannot change it.
6. Host key for pinning: from an admin shell on the tailnet, `ssh-keyscan -t ed25519 <vm-hostname> | sed 's/^[^ ]*/<vm-hostname>/'`. Compare the fingerprint with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the VM, then store the line as `DEPLOY_KNOWN_HOSTS`.

## 2. Tailnet side (the config repository)

- The VM's tailnet hostname follows its tag, and a new workload needs its own tag and grants (the platform's `docs/runbooks/onboard-service.md`).
- `policy/policy.hujson` needs `{"src": ["tag:ci"], "dst": ["tag:<workload>"], "ip": ["tcp:22"]}` plus a test that `tag:ci` reaches `<workload>:22` and nothing else.
  In the example, `tag:app` and `tag:app-staging` have it.
- A reusable, ephemeral key that outlives one job: on the edge, `sudo docker compose -f /opt/edge/compose.yml exec -T headscale headscale preauthkeys create --tags tag:ci --reusable --ephemeral --expiration 2160h` (90 days). The `node-admin` workflow's 24 h key is for the config repository's own CI. Put the key in the GitHub secret `TS_AUTHKEY` and its expiry date in the variable `TS_AUTHKEY_EXPIRES`; do not commit it.
- One shared `tag:ci` key means every app repo holding it can join as `tag:ci`. The SSH key is per app and forced to one gate, so the key alone reaches nothing, but rotate it if any repo is compromised.

## 3. GitHub side (app repo)

Create environments `staging` and `production`. The workflow itself gates `production`: its first job, which has no
environment and reads no secret, ends the run unless it was started from `main` (`refs/heads/main`) with the word
`production` typed in `confirm`; nothing is built before it passes. GitHub does not enforce an environment's reviewers on
a private repository (`proxmox-nodes.md`): set them, and the environment's deployment branches, where your plan offers
them, and rely on neither. An app whose release branch is not `main` changes the branch in that step and in `on.push`. Secrets come from 1Password (3.1) when the environment has `OP_SERVICE_ACCOUNT_TOKEN`, otherwise from the same-named GitHub secrets below; if both exist, 1Password wins.

| Kind | Name | Value |
|---|---|---|
| var (per environment) | `DEPLOY_HOST` | the VM's tailnet hostname, e.g. `app-staging` (not a route name; the platform's `onboard-service.md` § Which staging name goes where) |
| var | `TAILNET_LOGIN_SERVER` | `https://hs.<domain>` |
| var | `TS_AUTHKEY_EXPIRES` | e.g. `2027-01-20` (the job fails when it is past, warns inside 14 days) |
| secret | `TS_AUTHKEY` | key from step 2 |
| secret (per environment) | `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS` | private key from step 1.5, line from 1.6 |
| secret (per environment) | `APP_ENV` | the app's whole dotenv, one `KEY=value` per line |

The package must be readable by the repository's `GITHUB_TOKEN` (GHCR package settings → Manage Actions access).

### 3.1 1Password (one vault per app and environment)

| Item (exact name) | Type | Field | Becomes |
|---|---|---|---|
| `deploy-ssh-key` | SSH Key | `private key` (read in OpenSSH format) | `DEPLOY_SSH_KEY` |
| `deploy-known-hosts` | Secure Note or Login | `known_hosts` | `DEPLOY_KNOWN_HOSTS` |
| `tailnet-authkey` | Login or Password | `authkey`; `expires` as a **text** field holding a date such as `2027-01-20` | `TS_AUTHKEY`, `TS_AUTHKEY_EXPIRES` |
| `app-env` | Secure Note | the note body (the whole dotenv) | `APP_ENV` |

1. Create a shared vault per app and environment (for example `<app>-staging`) with service accounts enabled, and the four items above. Create all four: if any reference fails to resolve the whole load fails and every secret falls back to GitHub.
2. Create one service account per vault. A service account cannot be given more vaults afterwards, and it cannot read your Personal, Private or Employee vaults:
   `op service-account create "<app>-<environment>" --vault "<vault>:read_items" --expires-in 365d`.
   The token is shown once: save it in a vault this account cannot read (your Private vault) before leaving the terminal.
3. In the GitHub **environment** (so only a job in that environment reads it): secret `OP_SERVICE_ACCOUNT_TOKEN`; variables `OP_VAULT` (the vault name) and `OP_TOKEN_EXPIRES` (the token's expiry date).
4. Rotate yearly: create a new service account for the same vault, update the secret and `OP_TOKEN_EXPIRES`, delete the old account.

The first steps of the deploy job pick the source, install a pinned `op` (the action would otherwise download an unverified "latest"), load the secrets as masked step outputs (never exported to the whole job) and write a **Secret sources** list to the run summary. An expired token (`OP_TOKEN_EXPIRES` in the past), an unreachable 1Password or a missing item falls back to the GitHub secrets with a warning; a secret found in neither source fails the job. The token's expiry warns 14 days ahead; an unparseable `OP_TOKEN_EXPIRES` fails the job.

Once you trust the 1Password path, delete the GitHub copies; the fallback is then gone and a 1Password outage blocks deploys.

## 4. The app repo

- Copy `deploy.yml` to `.github/workflows/`, resolve each `# EDIT` line, and keep a `Dockerfile` at the root.
- Copy `compose.example.yml` to `compose.yml`: the image must be `${APP_IMAGE}`, and every service needs a `healthcheck`, because `--wait` and the rollback rely on it.
- Everything environment-specific comes from `APP_ENV`; nothing secret goes in `compose.yml`.

## 4.1 xstockstrat

The app repo already carries this; it differs from the template in five ways.

> **Production is live trading.** xstockstrat's `production` stack runs `TRADING_MODE=live` and places real orders;
> enable it knowingly.

- **Pipeline:** `.github/workflows/deploy-homelab.yml`, called by `deploy-dev.yml` (push to `main-dev` → `staging`) and
  `deploy-prod.yml` (push to `main` → `production`), from the same `docker-build.yml`
  images. Staging runs only while the repository variable `HOMELAB_STAGING_ENABLED` is `true`, production only while
  `HOMELAB_PRODUCTION_ENABLED` is `true`; enable production last. A manual run takes an environment and an already-built short
  SHA and deploys that commit's compose file; production runs only from `main`. On the `production` environment also set
  **Deployment branches** to `main` only.
- **Images:** 13 (12 services + `xstockstrat-db-migrator`). Each `:<short sha>` tag is resolved to a digest and written as
  `IMAGE_<SERVICE>=…@sha256:…` instead of one `APP_IMAGE`.
- **Compose file:** `deploy/homelab/compose.yml` (a root `compose.yml` would shadow local dev's `docker-compose.yml`). It needs
  Docker Compose ≥ v2.17.0 on the VM (a one-shot `service_completed_successfully` dependency counts toward `--wait`); install
  the edge's pins (the platform's `versions.yml`). `db-migrator` runs on every deploy before anything else starts, so a failed migration
  fails the release and rolls it back.
- **Rollback restores images, not schema;** migrations must stay backward compatible. A rolled-back migrator that finds the
  database clean and *ahead* of its own migrations skips that schema; dirty and ahead, it refuses and the rollback fails
  closed (fix by hand, the platform's `docs/runbooks/recovery.md`). This path is tested offline only, not yet against a real rollback.
- **Gate wait:** 300 s (`app_wait_seconds`, set by **guest**); twelve services start in dependency order. After any change to
  `app-deploy.sh`, run **guest** for each VM.

Extra inputs per environment, both in GitHub (environment secret) and 1Password (item in the same vault):

| GitHub | 1Password item | Value |
|---|---|---|
| `MTLS_CA` | `mtls-ca` (Secure Note, body) | base64 `{ca_cert, ca_key}` of this environment's own CA; leaves are minted per deploy |
| `APP_ENV` | `app-env` | `DB_PASSWORD`, `JWT_SECRET`, `BROKER_ACCOUNTS_ENCRYPTION_KEY`, `CONFIG_SECRETS_ENCRYPTION_KEY`, `SEED_USER_ID`, `APP_URL`; optional `SLACK_WEBHOOK_URL`, `SENDGRID_API_KEY`, `VAPID_*`. One single-line `KEY=value` per line |

Create `mtls-ca` with the other four items: one missing item sends every secret to the GitHub fallback.

- `DB_PASSWORD` is the role's SOPS value, `sops decrypt --extract '["db_role_app_<env>_password"]' secrets/home.sops.yaml` (the example's names).
  It must be URL- and dotenv-safe: no `$`, `@`, `:`, `/` or `#` (hex is).
- `APP_URL` is the edge name and not the VM's node name: in the example `https://app.public.example.com` (production) or
  `https://app-staging.public.example.com` (staging). `AGENT_PUBLIC_URL` and `UI_BASE_URL` are derived from it; do not set them.
- The pipeline appends `DB_HOST=db.ts.example.com`, `DB_NAME`/`DB_USER` (`app-production`/`app_production`
  or `app-staging`/`app_staging` in the example, as in `db-host.md`), `APPLICATION_ENV` (`production`/`development`),
  `TRADING_MODE` (`live`/`paper`), the image digests and the mTLS leaves after `APP_ENV`, which cannot override them.
- Six services use PgBouncer (6432), the rest connect directly (5432), all with `sslmode=require`. The direct Node services
  also verify the server certificate against `db_tls_ca_crt`, which the xstockstrat repo supplies as SOPS `homelab.DB_CA_CERT`
  (`DATABASE_CA_CERT` in the `.env`); without it they exit at boot. OTel is off.

New CA for one environment: in the xstockstrat repo,
`d=$(mktemp -d) && CERTS_DIR=$d CA_CN=xstockstrat-homelab-<env>-ca scripts/gen-dev-certs.sh >/dev/null && python3 -c 'import base64,json,sys; d=sys.argv[1]; print(base64.b64encode(json.dumps({"ca_cert":open(d+"/_ca/ca.pem").read(),"ca_key":open(d+"/_ca/ca-key.pem").read()}).encode()).decode())' "$d"`, then `rm -rf "$d"`.

Before the first deploy: the VM must be on the tailnet **before** the database host's **guest** run that writes its `hostssl` line. **guest**
checks only that both ports answer; to prove the role can log in, run from the VM (a user-defined network resolves tailnet names the way the compose project does):

```sh
read -rs PGPASSWORD && export PGPASSWORD   # the role password, typed, not on the command line
img='<db_probe_image, in the platform versions.yml>'
docker network create dbprobe
for port in 5432 6432; do
  docker run --rm --network dbprobe -e PGPASSWORD "$img" \
    psql "host=db.ts.example.com port=$port user=app_<env> dbname=app-<env> sslmode=require" -c 'select 1'
done
docker network rm dbprobe; unset PGPASSWORD
```

## 5. Operating it

| Need | Do |
|---|---|
| Deploy staging | push to `main` |
| Deploy production | Actions → deploy → Run workflow, from `main` → `production`, with `production` typed in `confirm` |
| What is running | on the VM: `sudo -u app env SSH_ORIGINAL_COMMAND=status /usr/local/bin/app-deploy /opt/<app> <app>` (the forced command ignores shell requests, so there is no interactive login with the deploy key) |
| Roll back by hand | same, with `SSH_ORIGINAL_COMMAND='rollback <release>'`; releases are the directory names in `/opt/<app>/releases` (last 5 kept) |
| Unhealthy release | the VM switches back to the previous release itself and the job fails |

## 6. Failure modes

| Failure | Effect | Handling |
|---|---|---|
| Edge or headscale down | the job cannot join the tailnet, so no deploy; running apps are unaffected | the platform's `docs/runbooks/recovery.md`; deploy by hand from an admin shell with the gate command above |
| `TS_AUTHKEY` expired | job fails at the first step with a clear error | mint a new key, update the secret and variable |
| 1Password unreachable, token expired or revoked, or an item missing | the job warns and uses the GitHub secrets where they exist (see the run summary); with none, it fails naming the secret | fix the vault or token (3.1), or restore the GitHub secret |
| GHCR unavailable | build or pull fails before anything changes | re-run the job |
| New release unhealthy | automatic rollback, job fails | read the container logs on the VM |
| Release does not render | the gate exits 2 before pulling; the log names only missing variables | add the variable to `APP_ENV`; anything else, run `docker compose config` on the VM as an admin |
| xstockstrat: Gatus UI probe red with 307 | `/trader/api/health` redirects to login | the app's public-health exemption (feature 271) is not deployed yet |
| xstockstrat: Gatus agent probe red with a 200 | `[BODY].resource` differs from the expected URL | `APP_URL` in `APP_ENV` is wrong for this environment |
| Job killed mid-deploy | `current` may point at a release that is not up | re-run, or `rollback <previous release>` |

## 7. Self-hosted runner instead

The gate script is the only thing the deploy needs, so the transport is replaceable: run a runner on the VM, drop the
tailscale and ssh steps from `deploy.yml`, and call `SSH_ORIGINAL_COMMAND=… /usr/local/bin/app-deploy …` locally. It
deploys while the edge is down, but the runner is a long-lived, patched-by-you process holding deploy rights that
executes whatever workflow code reaches it. The default here is the hosted runner (see the platform's `docs/decisions.md`).
