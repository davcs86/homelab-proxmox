#!/usr/bin/env bash
# Forced-command gate for one compose app; the deploy key can run nothing else. Install on the app VM as
# /usr/local/bin/app-deploy, then pin it: restrict,command="/usr/local/bin/app-deploy /opt/myapp myapp [wait seconds]" ssh-ed25519 <public key> gha-deploy
set -euo pipefail

app_dir="${1:?usage: app-deploy <app dir> <compose project> [wait seconds]}"
project="${2:?usage: app-deploy <app dir> <compose project> [wait seconds]}"
wait_seconds="${3:-120}"
keep=5
image_keep=2 # releases whose images survive: the newest ones, current and previous (all a rollback can reach)

die() { echo "app-deploy: $*" >&2; exit 2; }
if ! [[ "$wait_seconds" =~ ^[1-9][0-9]{1,2}$ ]] || (( wait_seconds < 30 || wait_seconds > 900 )); then
  die "wait seconds must be 30-900"
fi
compose() { local d="$1"; shift; docker compose --project-name "$project" --env-file "$d/.env" -f "$d/compose.yml" "$@"; }
# A dotenv parse error quotes .env content; only missing-variable names may reach the job log.
renders() {
  local err
  err="$(compose "$1" config -q 2>&1 >/dev/null)" && return 0
  grep -oE 'required variable [A-Za-z0-9_]+ is missing a value' <<<"$err" >&2 || true
  return 1
}

# Remove digest-pinned images of this app that none of the newest image_keep releases, current or previous names;
# in-use images survive (rmi refuses).
prune_images() {
  local keepfile repofile ref d
  keepfile="$(mktemp)"
  repofile="$(mktemp)"
  while read -r d; do compose "$d" config --images 2>/dev/null || true; done \
    < <({ newest_first | head -n "$image_keep"; readlink -f "$app_dir/current"; echo "${1:-}"; } | sort -u | sed '/^$/d') | grep -F '@sha256:' >"$keepfile" || true
  if [[ -s "$keepfile" ]]; then # an empty keep set means we could not learn what to keep: remove nothing
    sed 's/@sha256:.*$//' "$keepfile" | sort -u >"$repofile"
    while read -r ref; do
      grep -Fxq -- "${ref%@*}" "$repofile" || continue
      grep -Fxq -- "$ref" "$keepfile" || docker image rm -- "$ref" >/dev/null 2>&1 || true
    done < <(docker image ls --digests --format '{{.Repository}}@{{.Digest}}' | grep -F '@sha256:' | sort -u)
  fi
  rm -f "$keepfile" "$repofile"
}

read -r -a cmd <<<"${SSH_ORIGINAL_COMMAND:-}"
action="${cmd[0]:-}"
release="${cmd[1]:-}"
[[ "$action" == status ]] || [[ "$release" =~ ^[0-9a-f]{7,40}-[0-9]+$ ]] || die "release must look like <git sha>-<run id>"
rel="$app_dir/releases/$release"

newest_first() { find "$app_dir/releases" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2-; }
switch_to() { ln -sfn "$1" "$app_dir/current.new" && mv -T "$app_dir/current.new" "$app_dir/current"; }

case "$action" in
  put)
    name="${cmd[2]:-}"
    [[ "$name" == compose.yml || "$name" == .env ]] || die "put takes compose.yml or .env"
    install -d -m 0750 "$rel"
    umask 077
    cat >"$rel/$name.tmp"
    mv "$rel/$name.tmp" "$rel/$name"
    ;;

  deploy)
    ghcr_user="${cmd[2]:-}"
    [[ "$ghcr_user" =~ ^[A-Za-z0-9-]{1,39}$ ]] || die "deploy takes the registry user"
    [[ -f "$rel/compose.yml" && -f "$rel/.env" ]] || die "release $release is incomplete"
    IFS= read -r token
    previous="$(readlink -f "$app_dir/current" 2>/dev/null || true)"
    if ! renders "$rel"; then
      [[ "$(readlink -f "$rel")" == "$previous" ]] || rm -rf -- "$rel"
      die "release $release does not render (details suppressed; an admin can run compose config on the VM)"
    fi

    # Credentials live in a throwaway Docker config; nothing persists on the VM.
    cfg="$(mktemp -d)"
    trap 'rm -rf "$cfg"' EXIT
    printf '%s' "$token" | DOCKER_CONFIG="$cfg" docker login ghcr.io -u "$ghcr_user" --password-stdin >/dev/null
    DOCKER_CONFIG="$cfg" compose "$rel" pull

    switch_to "$rel"
    if compose "$rel" up -d --pull never --remove-orphans --wait --wait-timeout "$wait_seconds"; then
      echo "deployed $release"
      cur="$(readlink -f "$app_dir/current")"
      while read -r d; do
        [[ "$d" == "$cur" || "$d" == "$previous" ]] || rm -rf -- "$d"
      done < <(newest_first | tail -n +$((keep + 1)))
      prune_images "$previous" || true
    else
      echo "release $release did not become healthy" >&2
      if [[ -n "$previous" && -d "$previous" ]]; then
        switch_to "$previous"
        compose "$previous" up -d --pull never --remove-orphans --wait --wait-timeout "$wait_seconds" \
          && echo "rolled back to $(basename "$previous")" >&2
      fi
      exit 1
    fi
    ;;

  rollback)
    [[ -f "$rel/compose.yml" && -f "$rel/.env" ]] || die "release $release is not on this host"
    renders "$rel" || die "release $release does not render (details suppressed; an admin can run compose config on the VM)"
    switch_to "$rel"
    compose "$rel" up -d --pull never --remove-orphans --wait --wait-timeout "$wait_seconds"
    ;;

  status)
    newest_first | head -n "$keep" | xargs -r -n1 basename
    echo "current: $(basename "$(readlink -f "$app_dir/current")")"
    compose "$app_dir/current" ps
    ;;

  *) die "unknown action '$action' (put, deploy, rollback, status)" ;;
esac
