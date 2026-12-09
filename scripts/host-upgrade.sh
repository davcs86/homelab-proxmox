#!/usr/bin/env bash
# A Proxmox host's packages (spec 5.4), run as root over SSH stdin; --kernel allows a kernel change. Stdout is the summary;
# a pve-manager major change or removal is refused; the root dataset is snapshotted first; changed config files are kept.
set -euo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive UCF_FORCE_CONFFOLD=1
kernel=refuse
case "$#:${1:-}" in
  0:) ;;
  1:--kernel) kernel=allow ;;
  *) echo "usage: host-upgrade.sh [--kernel]" >&2; exit 2 ;;
esac
keep=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

refuse() {
  echo "refused: $1; nothing upgraded"
  exit 1
}
major() {
  local v="${1#*:}"
  echo "${v%%.*}"
}

read -r dataset fstype < <(findmnt -n -o SOURCE,FSTYPE /)
[ "$fstype" = zfs ] || refuse "the root filesystem is $fstype, not ZFS"

apt-get -q update >&2
# One line per package: name, installed version (- when new), candidate (removed when apt would remove it).
changes="$(apt-get -s "${keep[@]}" full-upgrade | awk '
  $1 == "Inst" { old = "-"; new = $3; if ($3 ~ /^\[/) { old = $3; new = $4 }
                 gsub(/[][()]/, "", old); gsub(/[()]/, "", new); print $2, old, new }
  $1 == "Remv" { print $2, "-", "removed" }')"
if [ -z "$changes" ]; then
  echo "nothing to upgrade: no snapshot taken"
  exit 0
fi

echo "plan:"
while read -r pkg old new; do echo "$pkg $old -> $new"; done <<< "$changes"
kernels=()
while read -r pkg old new; do
  case "$pkg" in
    pve-manager)
      [ "$new" != removed ] || refuse "the upgrade would remove pve-manager"
      [ "$old" = - ] || [ "$(major "$old")" = "$(major "$new")" ] \
        || refuse "pve-manager $old -> $new is a major-version change (the proxmox-nodes runbook's manual upgrade)"
      ;;
    proxmox-kernel-[0-9]* | pve-kernel-[0-9]* | linux-image-* | proxmox-default-kernel) kernels+=("$pkg") ;;
  esac
done <<< "$changes"
if [ "${#kernels[@]}" -gt 0 ] && [ "$kernel" = refuse ]; then
  refuse "a kernel change (${kernels[*]}) needs the input kernel: upgrade kernel"
fi

snapshot="$dataset@pre-upgrade-$(date -u +%Y%m%dT%H%M%SZ)"
zfs snapshot "$snapshot"
echo "snapshot: $snapshot"
apt-get -y "${keep[@]}" full-upgrade >&2
echo "upgraded: $(wc -l <<< "$changes") package(s)"
