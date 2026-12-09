# Tenant versions

The example's tenant image pins (`inventory/group_vars/all/tenant-versions.yml` in this instance), one row each. The digests
are fake: no such image exists. The rows keep the pin cell the bump script rewrites, so the platform's tests can bump them.

| Component | Pin | Why this one |
|---|---|---|
| ok API (`ok_api_image`) | `ghcr.io/example/ok-api@sha256:11111111…`, digest only (commit `1111111`, 2026-12-01) | fixture: a pair with the UI, bumped together |
| ok UI (`ok_ui_image`) | `ghcr.io/example/ok-ui@sha256:22222222…`, digest only (commit `1111111`, 2026-12-01) | fixture: built from the same commit as the API |
| ok-mcp (`ok_mcp_image`) | `ghcr.io/example/ok-mcp@sha256:33333333…`, digest only (commit `3333333`, 2026-12-01) | fixture: a single-image tenant |
| ok-files (`ok_files_image`) | `ghcr.io/example/ok-files@sha256:44444444…`, digest only (commit `4444444`, 2026-12-01) | fixture: a single-image tenant with a link |
