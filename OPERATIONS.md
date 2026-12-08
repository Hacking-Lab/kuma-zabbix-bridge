# Bridge operations

## Before upgrading

1. Record the running image references and prepare a tested rollback. Take a protected backup of the effective Compose and Traefik configuration, the app bind mount and configuration, the Kuma database, Kuma data and uploads, and the current landing directory. For MariaDB use a consistent database backup. For SQLite use a consistent snapshot including its journal state or quiesce Kuma first. Leave data volumes in place.
2. Retain the deployed `/opt/app/config.ini`. The checkout uses an ignored local file and a checked-in [template](root/opt/app/config.example.ini). Merge absent settings manually. The production path in the reconciliation notes is `/opt/applic/kuma.compass-security.com/app-kuma-zabbix-bridge/config.ini`. Keep credentials out of source control, backups shared for support, and terminal transcripts. Grant read access only to the service account that needs it.
3. Set `[kuma] url` to the internal Socket.IO address, for example `http://uptime-kuma-compass-security:3001` where that alias exists. Use HTTPS `public_url` for landing links and `http://kuma-zabbix-bridge:8080` for the bridge's internal `base_url` where that service name resolves. Avoid changing an existing working check authority casually. A change of origin requires a reviewed migration of existing monitor URLs. Keep port 3001 and bridge port 8080 within trusted networks. Plain internal HTTP carries Kuma credentials. Restrict network membership and who can attach containers.
4. Install or mount the verified Zabbix CA certificate, for example at `/usr/local/share/ca-certificates/compass-ca.crt`, and configure `ca_bundle`. Confirm the file exists and is readable inside the container. Alternatively, update the image's OS CA bundle and configure that bundle path. If `ca_bundle` is omitted the client checks `REQUESTS_CA_BUNDLE`, then `SSL_CERT_FILE`, then the Requests default. Verification stays enabled.
5. Set `only_problem_triggers=false`, retain the production whitelist as needed, and check the debug view. The wide Traefik and LiteLLM patterns can include systemd network and volume units. For multi-host triggers, discovery chooses the first host in lexicographic host-ID order and the debug view reports all candidate IDs. Reconciliation stops on overlapping check identities. Evaluate that output before apply.
6. Rotate the old sync token because earlier query-string calls exposed it to access logs. Replace query-string callers with CLI invocations. Diagnostic clients use a header and should also avoid recording it. Review historical logs and rotate any other credentials found there. The observed intermittent external Flask sync timeout has an unestablished root cause. The new CLI connects directly through the configured internal Kuma URL.
7. Audit host and container cron entries, CI and other schedulers for legacy monitor or page jobs and retire duplicate jobs. The legacy delete utility exits with CLI guidance. The YAML exporter still generates a separate curated-page template and performs read-only Kuma operations. Keep one bridge scheduler and run manual maintenance outside its window. CLI operations use shared file locking in `/opt/app/runtime`. Persist/share that directory for all callers and run with consistent user and permissions. Keep `/opt/app/backups` and `/opt/app/data` writable and persistent for jobs. A standalone image upgrade must mount those directories if it needs to preserve their contents.

## Traefik access before page creation

The production router is outside this checkout. Apply the following label changes to the existing Kuma service in the production deployment configuration during an approved change. Preserve other labels, the external network, existing TLS setup, file-provider middleware, and the priority-200 `kuma-health` router for `/health/` and `/status/health`.

```yaml
- "traefik.http.routers.kuma-compass.entrypoints=websecure"
- "traefik.http.routers.kuma-compass.rule=Host(`kuma.compass-security.com`)"
- "traefik.http.routers.kuma-compass.priority=10"
- "traefik.http.routers.kuma-compass.tls=true"
- "traefik.http.routers.kuma-compass.service=kuma-compass"
- "traefik.http.routers.kuma-compass.middlewares=KumaCompassSecurityHeaders@file"
- "traefik.http.routers.kuma-compass-priv.entrypoints=websecure"
- "traefik.http.routers.kuma-compass-priv.rule=Host(`kuma.compass-security.com`) && PathRegexp(`(?i)^/(socket[.]io|dashboard|settings|api/(status-page|badge)|status/zabbix-infrastructure)`)"
- "traefik.http.routers.kuma-compass-priv.priority=100"
- "traefik.http.routers.kuma-compass-priv.tls=true"
- "traefik.http.routers.kuma-compass-priv.middlewares=compass-ip-whitelist@file,KumaCompassSecurityHeaders@file"
- "traefik.http.routers.kuma-compass-priv.service=kuma-compass"
```

The rule covers case variants of the Kuma paths and dedicated slug. Validate the rendered Compose file, inspect effective router priority and attached middleware, and verify network access from a genuinely external non-allowlisted client. Expect HTTP 403 for these paths, then verify access from an allowlisted client. Before the page exists, its authorized response can be a Kuma missing-page response.

```text
/status/zabbix-infrastructure
/api/status-page/zabbix-infrastructure
/api/status-page/heartbeat/zabbix-infrastructure
```

Also test upper-case variants, the RSS path, aliases/custom domains, the site's root and redirects, direct host ports, and alternate hostnames/routers. Verify trusted forwarded IP configuration and ensure spoofed forwarding headers cannot grant access. Confirm the dedicated page is neither the root entry page nor bound to an unprotected custom domain. Retest the health router and all curated pages, including their browser API calls. The shared API rule can leave public curated HTML available while blocking its data and badges. Keep the existing policy pending a separately approved review. Kuma can persist `published=true` even when requested otherwise. Treat effective access controls as the boundary and set `[status_page] protected_deployment=true` only after verification.

## Preview, apply and acceptance

On the deployment host, validate Compose and stage the updated scripts or rebuild and recreate the bridge service while retaining the existing configuration. These are commands for an authorized rollout. For the production bind-mounted app, stage the app files separately from the config and preserve the bound paths. Copy the bridge files over the existing app directory. The installed host also has separate YAML-driven page writers and curated YAML definitions. Preserve those host-managed files and keep their jobs outside the bridge reconciliation window.

```sh
docker compose config --quiet
docker compose up -d --build kuma-zabbix-bridge
docker compose exec -T -w /opt/app kuma-zabbix-bridge /opt/venv/bin/python sync-kuma.py --preview
docker compose exec -T -w /opt/app kuma-zabbix-bridge /opt/venv/bin/python create_status_pages_by_host.py --preview
docker compose exec -T -w /opt/app kuma-zabbix-bridge /opt/venv/bin/python daily-sync.py --apply
```

Review discovery counts, URL conflicts, and planned changes in preview. Existing HTTP monitors with matching names and equivalent URLs, including literal spaces, retain their IDs. Existing monitor intervals are preserved. New monitors use the configured interval, retry interval, and retry count. Newly created monitors carry a deterministic ownership marker in their description. Legacy monitors can be matched for checks and page assignments, but do not qualify for CLI deletion. Review them individually in Kuma. The legacy `delete_missing` setting cannot authorize removal. Use standalone `--apply --delete-missing` only after inspecting preview candidates. The cap is the smaller of 10 or 10% of expected inventory rounded down, with a minimum of one. A failed creation, ambiguous ownership, incomplete inventory, or a status-page reference blocks deletion. The daily workflow never passes the deletion option.

After apply, verify representative healthy/problem/recovery checks and compare page group membership and unique monitor IDs with current discovery. Inspect a backup using a private terminal or count groups without printing the snapshot. Kuma's save rewrites group membership rows when a write is necessary. The bridge preserves existing group IDs and the icon, skips unchanged pages, and verifies the save response and independent Socket.IO and HTTP readback. If Kuma rejects or ignores a requested publication setting, the command exits nonzero. An initial add followed by a failed save may leave an empty page behind. Inspect it through the restricted endpoint and rerun after resolving the cause.

Only `zabbix-infrastructure` is managed. Verify that `datacenter-green`, `health`, `mikrotik`, `fileserver`, `security-analyst`, `llm`, `filebox`, `git`, `gitlab-runners`, and `compass-infrastructure` still behave as expected. Production counts and IDs in the reconciliation notes are observations and will change as inventory changes.

The landing consumer and its shared volume are outside this checkout. Confirm before enabling jobs that the consumer reads `/opt/app/data/status_pages.json` (or the corresponding path in its own container) from the same directory mount. Mount the directory, since atomic replacement changes the file inode. Verify UTC ISO `generated_at` and published `pages` entries with `title`, `slug`, `url`, and `kuma_url`. The `url` field is the page's public HTTPS URL. The `kuma_url` field is the public HTTPS Kuma base URL, matching the installed host exporter. Only set `[landing] include_infrastructure=true` when policy explicitly permits it and the landing page has been verified protected. Keep the default exclusion for a public directory.

## Restore and rollback

Pause orchestration and preserve the current failed state for inspection. Use the UTC-stamped snapshot from `/opt/app/backups` for a page-only rollback. Read group assignments from `public_page.publicGroupList`. For a snapshot written by this repository, read page settings directly from `socket_config`. For a snapshot written by the previous host script, read them from `socket_config.config`. Validate the dedicated slug and monitor IDs. Through Kuma's authorized UI, restore its settings, icon and assignment order from the snapshot. If restoring through the pinned Socket.IO client, use `saveStatusPage` with the dedicated slug, saved socket config, saved icon as the third argument, and the saved groups. Replace saved group IDs with currently valid IDs matched by group name, or omit IDs for groups that must be recreated. Keep URL-sharing fields from the snapshot. Read back configuration and groups to confirm restoration. The snapshot stores the icon reference. Use the deployment's data/uploads backup if the icon file must also be restored. Verify publication and access again. Restore the prior exported JSON atomically if a stale or incorrect directory was emitted.

For a full rollback, restore the prior scripts/image and effective configuration, recreate the bridge, and validate the existing volume mounts and check URLs. If a data rollback is required, quiesce the affected services and restore the coordinated Kuma database and data snapshot using its tested procedure. Preserve the restricted routers during rollback. Backups are pruned only after verified writes and only for matching dedicated-page snapshot filenames. Set `backup_retention` from 1 to 365.

## Scheduling after verification

Confirm the host's timezone and schedule only after the approved rollout and an end-to-end apply. Precreate `/var/log/kuma-zabbix-sync.log` as root:root with mode 0600 without truncating any existing log. Example root crontab for the deployment host, after confirming Docker's path and that Compose identifies the correct service.

```cron
0 6 * * * cd /opt/applic/kuma.compass-security.com && /usr/bin/docker compose exec -T -w /opt/app kuma-zabbix-bridge /opt/venv/bin/python daily-sync.py --apply >> /var/log/kuma-zabbix-sync.log 2>&1
```

```text
/var/log/kuma-zabbix-sync.log {
    weekly
    rotate 12
    compress
    delaycompress
    missingok
    notifempty
    create 0600 root root
}
```

Alert on a nonzero cron exit and on missing successful completion within the expected daily window. In addition, monitor the landing file's `generated_at` if it is required by the consumer. The cron and logrotate entries are examples awaiting rollout verification.

For a sanitized production comparison, use the effective bridge scripts, dependency versions, redacted INI, active Compose labels and network/volume declarations, Traefik router/middleware names and priority settings, the landing consumer and a redacted JSON sample, and scheduler definitions. Omit tokens, passwords, private network allowlist values, actual host inventories, generated backups, and live logs.
