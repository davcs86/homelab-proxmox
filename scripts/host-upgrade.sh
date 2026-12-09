#!/usr/bin/env bash
# A Proxmox host's packages (spec 5.4), run as root over SSH stdin; --kernel allows a kernel change. Stdout is the summary;
# refused before the snapshot: any removal, tailscale in the plan, a pve-manager major change, a kernel change without --kernel.
set -euo pipefail
logs=/var/log/homelab

refuse() {
  echo "refused: $1; nothing upgraded"
  exit 1
}

major() {
  local v="${1#*:}"
  echo "${v%%.*}"
}

main() {
  export LC_ALL=C DEBIAN_FRONTEND=noninteractive UCF_FORCE_CONFFOLD=1
  local kernel=refuse
  case "$#:${1:-}" in
    0:) ;;
    1:--kernel) kernel=allow ;;
    *) echo "usage: host-upgrade.sh [--kernel]" >&2; exit 2 ;;
  esac
  local keep=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

  install -d -m 0750 "$logs"
  # Held until the detached upgrade below exits, even when this script is gone.
  exec 9> "$logs/upgrade.lock"
  flock -n 9 || refuse "an upgrade is already running on this host (its lock, $logs/upgrade.lock, is held)"

  local dataset fstype
  read -r dataset fstype < <(findmnt -n -o SOURCE,FSTYPE /)
  [ "$fstype" = zfs ] || refuse "the root filesystem is $fstype, not ZFS"

  apt-get -q update < /dev/null >&2
  local plan
  plan="$(apt-get -s "${keep[@]}" full-upgrade < /dev/null | awk '$1 ~ /^(Inst|Conf|Remv|Purg)$/')"

  # Plan lines only: apt also names held packages in its kept-back list, and a held tailscale is the wanted state.
  local removed held
  removed="$(awk '$1 == "Remv" || $1 == "Purg" { print $2 }' <<< "$plan" | sort -u | paste -sd ' ')"
  held="$(awk '$2 == "tailscale" { print $2; exit }' <<< "$plan")"
  [ -z "$removed" ] || echo "the plan removes: $removed (removals are the owner's, by hand)"
  [ -z "$held" ] || echo "the plan changes tailscale: a held package never appears in the plan, so its hold is missing"
  if [ -n "$removed$held" ]; then
    refuse "packages this job never removes or changes: $(awk '$1 == "Remv" || $1 == "Purg" || $2 == "tailscale" { print $2 }' \
      <<< "$plan" | sort -u | paste -sd ' ')"
  fi

  # One line per package to install or upgrade: name, installed version (- when new), candidate.
  local changes
  changes="$(awk '$1 == "Inst" { old = "-"; new = $3; if ($3 ~ /^\[/) { old = $3; new = $4 }
                 gsub(/[][()]/, "", old); gsub(/[()]/, "", new); print $2, old, new }' <<< "$plan")"
  if [ -z "$changes" ]; then
    echo "nothing to upgrade: no snapshot taken"
    exit 0
  fi

  echo "plan:"
  local pkg old new kernels=()
  while read -r pkg old new; do echo "$pkg $old -> $new"; done <<< "$changes"
  while read -r pkg old new; do
    case "$pkg" in
      pve-manager)
        [ "$old" = - ] || [ "$(major "$old")" = "$(major "$new")" ] \
          || refuse "pve-manager $old -> $new is a major-version change (the proxmox-nodes runbook's manual upgrade)"
        ;;
      proxmox-kernel-[0-9]* | pve-kernel-[0-9]* | linux-image-* | proxmox-default-kernel) kernels+=("$pkg") ;;
    esac
  done <<< "$changes"
  if [ "${#kernels[@]}" -gt 0 ] && [ "$kernel" = refuse ]; then
    refuse "a kernel change (${kernels[*]}) needs the input kernel: upgrade kernel"
  fi

  local stamp snapshot log
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  snapshot="$dataset@pre-upgrade-$stamp"
  zfs snapshot "$snapshot"
  echo "snapshot: $snapshot"

  # Its own session, HUP and PIPE ignored, output to the log: it finishes when the SSH channel closes; bash keeps fd 9.
  log="$logs/upgrade-$stamp.log"
  # shellcheck disable=SC2016  # the inner bash expands $0 (the log) and $@ (the options)
  setsid -f -w nohup bash -c 'trap "" HUP PIPE; apt-get -y "$@" full-upgrade < /dev/null > "$0" 2>&1 9>&-; rc=$?; exit "$rc"' \
    "$log" "${keep[@]}" < /dev/null > /dev/null 2>&1 &
  local rc=0
  wait "$!" || rc=$?
  tail -n 20 "$log" >&2
  [ "$rc" = 0 ] || { echo "the upgrade failed (exit $rc): $log on the host"; exit "$rc"; }
  echo "upgraded: $(wc -l <<< "$changes") package(s); log: $log"
}

main "$@"
