#!/usr/bin/env bash
# lint.sh: what CI's lint job runs, every linter to its end; exits 1 when any failed. Needs the platform checked out at
# ../platform with its collections installed (scripts/install-collections.sh there), and yamllint, ansible-lint, shellcheck.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
home="$PWD" rc=0
# As the home workflows pass them: the platform's roles first, its variables, the example as the instance.
syntax() (
  cd ../platform || exit 1
  export PLATFORM_INSTANCE_DIR="$home/examples/instance-home" ANSIBLE_ROLES_PATH="roles:$home/roles"
  # shellcheck source=/dev/null
  . scripts/instance.sh || exit 1
  for p in "$home"/playbooks/*.yml; do
    ansible-playbook --syntax-check "$p" -e @playbooks/group_vars/all/versions.yml -e @playbooks/group_vars/all/instance.yml || exit 1
  done
)
echo "== yamllint"; yamllint -s . || rc=1
echo "== ansible-lint"
ANSIBLE_ROLES_PATH=roles:../platform/roles ANSIBLE_COLLECTIONS_PATH=../platform/collections ansible-lint || rc=1
echo "== playbook syntax"; syntax || rc=1
echo "== shellcheck"; shellcheck scripts/*.sh templates/app-deploy/*.sh roles/pve_host/files/pve-heartbeat || rc=1
echo "== actionlint"; ../platform/scripts/lint-workflows.sh . || rc=1
exit "$rc"
