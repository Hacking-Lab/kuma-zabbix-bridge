# Codex implementation instructions — Zabbix / Uptime Kuma bridge

## Mission
Reconcile this Git repository with the working production changes made on nczhwkuma01 on 8 December 2026. Implement and test changes in the repository, not on production. Inspect existing code, configuration, deployment manifests, documentation and tests before editing. Preserve unrelated functionality and local changes. Do not deploy, push, commit, contact production APIs or retrieve production credentials without explicit approval. Report differences between this specification and the repository. Treat production observations below as acceptance evidence, not hardcoded inventory.

## Production baseline
- Zabbix 7.0.26 API, Bearer authentication, internal CA.
- Uptime Kuma 2, Python uptime-kuma-api 1.2.1; Flask bridge in Alpine/s6 container, Python venv /opt/venv, application /opt/app, port 8080.
- Compose service DNS: kuma-zabbix-bridge; Kuma container DNS: uptime-kuma-compass-security, port 3001.
- Host deployment directory /opt/applic/kuma.compass-security.com; application bind mount app-kuma-zabbix-bridge -> /opt/app. Bridge container currently kumacompass-securitycom-kuma-zabbix-bridge-1. Prefer compose service names in portable documentation where possible.
- External Kuma URL https://kuma.compass-security.com. External Socket.IO is IP restricted and returned 403 from the bridge; internal HTTP Socket.IO works. Standalone CLI authentication succeeded whereas the Flask HTTP sync handler intermittently timed out even with 60s timeout. Root cause not established.
- Verified 348 discovered triggers, 146 host groups, 348 unique status-page monitor assignments, 11 total status pages, dedicated page ID 12. Missing Carbonio monitor recreated as ID 351. These numbers and IDs are observations only.
- Dedicated page create and update succeeded; backup written to /opt/app/backups/zabbix-infrastructure-20261208-100029-069048.json; update exited 0. Backup contents and external IP whitelist enforcement not yet independently confirmed. Kuma persisted published=true even when false was requested. No custom domains on dedicated page.

## Configuration
Use config.ini beside application scripts, ConfigParser(interpolation=None). Preserve existing compatible options; provide a sanitized config.example.ini and document migration. Never commit real tokens, passwords, production backup data or generated logs. Ensure ignore rules cover secrets, backups and generated runtime data without hiding required tracked templates. Do not overwrite deployed config.ini during upgrade.

```ini
[zabbix]
url = https://zabbix.compass-security.net/api_jsonrpc.php
token = REPLACE_ME
cache_ttl_seconds = 3600
ca_bundle = /usr/local/share/ca-certificates/compass-ca.crt
[flask]
host = 0.0.0.0
port = 8080
base_url = http://kuma-zabbix-bridge:8080
[kuma]
enabled = true
public_url = https://kuma.compass-security.com
api_timeout = 60
url = http://uptime-kuma-compass-security:3001
username = REPLACE_ME
password = REPLACE_ME
sync_token = REPLACE_ME
monitor_interval = 300
monitor_retry_interval = 60
monitor_max_retries = 3
delete_missing = false
[status_page]
slug = zabbix-infrastructure
title = Zabbix Infrastructure Monitoring
description = Compass Security infrastructure monitored by Zabbix, grouped by hostname.
published = true
auto_refresh_interval = 300
[monitoring]
service_whitelist =
    sshd*not running
    http*not running
    nginx*not running
    traefik*not running
    docker*not running
    carbonio*not running
    gitlab-runner*not running
    litellm*not running
    ollama.service*not running
    open-webui.service*not running
    vllm-gemma4*not running
    *Zabbix agent is not available
    *Liveness*
    *Cluster*
    *Website*not available
host_denylist =
    *test*
only_problem_triggers = false
```
Keep whitelist semantics compatible with production. Broad traefik/litellm globs also match network and volume systemd units; report this rather than silently narrowing. Verify CA bundle exists and TLS verification remains enabled; support REQUESTS_CA_BUNDLE and SSL_CERT_FILE where appropriate. Internal HTTP carries credentials; restrict Docker network access and do not expose port 3001 or bridge port externally unnecessarily.

## 1. app.py — trigger discovery and health checks
- Use Zabbix JSON-RPC trigger.get instead of legacy systemd item lastvalue discovery. Bearer auth, request timeouts, CA verification, validate RPC errors and malformed results. Retrieve triggerid, description, priority, value, lastchange, status, state, selectHosts hostid/host/name, expanded descriptions, monitored/active triggers. Preserve host visible name, technical name and hostid. Handle multi-host triggers deterministically; report ambiguous mappings.
- Match multiline service whitelist against trigger descriptions using glob/fnmatch; host denylist against visible name, technical name and hostid. Preserve existing slug normalization and monitor naming `hostname / service-slug` to avoid duplicates. Detect collisions and abort unsafe reconciliation. Do not filter healthy triggers out of permanent discovery. only_problem_triggers=false is required for normal synchronization; reject destructive reconciliation when true. Failed-only debug filtering is separate.
- Preserve /health, /cache, /services, /debug/triggers, /check/<hostname>/<service> compatibility. Debug fields include host, zabbix_host, hostid, description, service, whitelisted, host_denied, allowed, value, severity. Restrict sensitive diagnostic routes to trusted callers/network.
- Cache discovery metadata for 3600 seconds, not live trigger health for an hour. Fetch current state by trigger ID or use a short explicitly configured state cache; coalesce/batch where practical. Return HTTP 200 only for known healthy monitored triggers, non-2xx for problem, missing, disabled, unknown or API failure. Do not treat stale health as healthy. Document status codes and test recovery.
- Build monitor URLs with base_url including :8080 and percent-encode path segments (especially host names with spaces). Maintain compatibility with existing literal-space URLs; normalize equivalent URLs when comparing, avoid mass recreation. Validate exact ownership and expected URL, not only a loose prefix or name.

## 2. sync-kuma.py — standalone monitor reconciliation
Implement CLI with --preview (default), --apply and optional --delete-missing (requires --apply). Use shared application reconciliation logic, preferably refactor out of Flask request handlers; production workaround used app.test_request_context and direct sync_kuma() invocation. Standalone execution must not depend on Flask HTTP availability. Use configured internal Kuma URL, credentials and timeout. Use process lock (fcntl.flock) and ensure all mutating entry points share locking or disable legacy mutation endpoints. Avoid deadlocks with daily orchestration lock.
- Discover fresh complete inventory. Abort on empty/failed/partial discovery or duplicate names/IDs; no deletion after failed creation or ambiguous ownership. Compare expected name and normalized URL; report same-name wrong-URL conflicts instead of silently skipping or overwriting unrelated monitors. Never delete unrelated/manual monitors. Deletion disabled by default; explicit preview of deletion candidates, explicit opt-in and sensible deletion guardrails. No automatic deletion in daily job.
- HTTP monitors: GET, interval 300, retryInterval 60, maxretries 3, accepted_statuscodes ["200-299"], timeout 48, maxredirects 10, ignoreTls=False; use configuration for intervals. Kuma 2 compatibility: uptime-kuma-api 1.2.1 add_monitor does not accept conditions; working implementation uses api._build_monitor_data(type=MonitorType.HTTP, ...), sets data["conditions"]=[], then api._call("add", data). Isolate private API usage in adapter and test. Check server response, including monitorID and explicit failures.
- JSON stdout summary compatible with status, dry_run, delete_missing, discovered, created_count, existing_count, failed_count, deleted_count, would_delete_count, created, existing, failed, deleted, would_delete, http_status, duration_seconds. Preview created entries use result=DRY_RUN. Errors to stderr, nonzero exit on failure. Avoid credentials in output. Daily logs should summarize rather than dump full inventory.
- Legacy /sync-kuma-preview and /sync-kuma routes: inspect callers before removal. Prefer CLI; disable HTTP mutation by default or retain explicitly enabled compatibility with shared locking and Authorization: Bearer (constant-time comparison). Query token was exposed in access logs; document rotation and removal of query-string authentication, with migration if needed. Do not claim HTTP timeout root cause fixed.

## 3. create_status_pages_by_host.py — dedicated generated status page
Replace obsolete script that hardcoded credentials/external URL and modified compass-security slug. CLI --preview default, --apply explicit. Read config, authenticate internally, discover fresh inventory, match existing bridge monitors by validated name/URL; abort if any expected monitor missing or duplicated. Group by visible hostname, sort groups and service names case-insensitively, assign weights starting at 1. Monitor list entries id, name=service slug, sendUrl=False, type (serialize enum value). Refuse any target slug other than zabbix-infrastructure. Never modify the ten existing curated pages. Preview must not create/save pages.
- Use api.get_status_pages(); if absent, api.add_status_page(slug,title); get config via api._call("getStatusPage",slug). This Socket.IO method returns config, not groups. Read existing groups via GET /api/status-page/<slug> on internal Kuma URL. Validate HTTP status and schema.
- Before updating existing page, save JSON backup of socket_config and public_page including groups. Production format: backups/zabbix-infrastructure-YYYYMMDD-HHMMSS-microseconds.json UTC, directory mode 0700, files 0600, exclusive creation. Fail before mutation if backup fails. Document restore procedure and implement bounded configurable retention (do not delete unrelated files; only prune after verified successful save). Preserve existing config fields unless intentionally managed. Preserve existing icon and group IDs when supported; avoid unnecessary writes/recreating groups if unchanged, and document any unavoidable behavior.
- Update slug, title, description, published, autoRefreshInterval, showTags=False, showPoweredBy=False, showCertificateExpiry=False. Set analyticsType/analyticsId/analyticsScriptUrl to None if analyticsType absent. Preserve icon when calling save; inspect installed API semantics. Working production call: api._call("saveStatusPage", (slug,page_config,"",groups)). Validate returned publicGroupList, then independently read back config and HTTP groups, verify exact expected group membership and unique IDs. Log concise counts, not full response. Fail nonzero on mismatch. Do not assume published=false is honored: production persisted true. Publication is not authentication; do not create a page on an unprotected deployment.
- Production curated pages to preserve: datacenter-green, health, mikrotik, fileserver, security-analyst, llm, filebox, git, gitlab-runners, compass-infrastructure. Existing YAML-driven scripts should retain their separate purpose; inspect obsolete scripts and document deprecation, do not delete blindly.

## 4. refresh-pages.py — landing directory
Read config; authenticate with internal URL; generate links using HTTPS public_url only. Enumerate status pages, get config via getStatusPage, skip unpublished pages, sort by title. Production output /opt/app/data/status_pages.json with generated_at UTC ISO timestamp and pages [{title,slug,url,kuma_url}]; write atomically using temporary file and replace. Verify landing-page consumer schema and shared volume before changing it. Preserve existing curated pages. IMPORTANT: whether to list the new infrastructure page publicly was not decided. Default to excluding zabbix-infrastructure from public export regardless of published flag; make inclusion explicit configurable opt-in only for an appropriately protected landing page. Test both modes. Avoid logging sensitive inventory.

## 5. daily-sync.py — orchestration
CLI --preview default or --apply. Exclusive daily lock; subprocesses use sys.executable, application directory, check=True, timeout 1800 per step, fail fast and nonzero on errors. Timestamped concise logs and durations. Apply sequence: sync-kuma.py --apply (no deletion), create_status_pages_by_host.py --apply, refresh-pages.py. Preview sequence: monitor preview, page preview, skip export. Improve preview to report planned monitor creations and page assignments without requiring those monitors to exist yet, or clearly report page preview deferred; no mutations. Avoid logging full JSON inventory in daily mode. Test failure propagation and concurrent invocation. Ensure no other scheduler or legacy script races with this workflow.

## 6. Traefik / Docker Compose
Inspect existing compose manifests. Preserve all unrelated labels, networks, TLS and middleware. Production router configuration:
```yaml
- "traefik.http.routers.kuma-compass.entrypoints=websecure"
- "traefik.http.routers.kuma-compass.rule=Host(`kuma.compass-security.com`)"
- "traefik.http.routers.kuma-compass.priority=10"
- "traefik.http.routers.kuma-compass.tls=true"
- "traefik.http.routers.kuma-compass.service=kuma-compass"
- "traefik.http.routers.kuma-compass.middlewares=KumaCompassSecurityHeaders@file"
- "traefik.http.routers.kuma-compass-priv.entrypoints=websecure"
- "traefik.http.routers.kuma-compass-priv.rule=Host(`kuma.compass-security.com`) && (PathPrefix(`/socket.io`) || PathPrefix(`/dashboard`) || PathPrefix(`/settings`) || PathPrefix(`/api/status-page`) || PathPrefix(`/api/badge`) || PathPrefix(`/status/zabbix-infrastructure`))"
- "traefik.http.routers.kuma-compass-priv.priority=100"
- "traefik.http.routers.kuma-compass-priv.tls=true"
- "traefik.http.routers.kuma-compass-priv.middlewares=compass-ip-whitelist@file,KumaCompassSecurityHeaders@file"
- "traefik.http.routers.kuma-compass-priv.service=kuma-compass"
```
Preserve kuma-health router priority 200 and existing /health/ and /status/health routing. Do not weaken whitelist to fix internal API. Review aliases, root redirects, alternate status routes, direct published ports, other routers and trusted forwarded IP configuration. Existing API restriction may affect public status pages; report and test, do not silently relax it. Document external non-whitelisted tests expecting 403 for /status/zabbix-infrastructure, /api/status-page/zabbix-infrastructure, /api/status-page/heartbeat/zabbix-infrastructure; verify authorized access and existing pages too. Running label verified on production, enforcement not yet confirmed. If compose is outside repo, provide separate deployment patch/instructions rather than inventing a manifest.

## 7. Operations documentation and scheduling
Provide deployment/rollback runbook, config migration, CA setup, preview/apply commands, verification of saved groups, backup inspection and restoration, external security checks, and credential rotation (sync token was previously logged). Document production backup before deployment and preserve volumes/config. No production execution. Provide example root cron only after full verification:
```cron
0 6 * * * /usr/bin/docker exec -w /opt/app kumacompass-securitycom-kuma-zabbix-bridge-1 /opt/venv/bin/python daily-sync.py --apply >> /var/log/kuma-zabbix-sync.log 2>&1
```
Prefer portable compose invocation if supported. Confirm host timezone, remove duplicate legacy jobs, precreate log 0600 root:root. Provide logrotate example weekly, rotate 12, compress, delaycompress, missingok, notifempty, create 0600 root root. Cron and log rotation were proposed, not verified installed. Document alerting on failed/stale daily runs.

## 8. Tests and acceptance
Use mocks/fixtures or isolated disposable test environment, never production. Test discovery whitelist/denylist, healthy/problem/recovery, unknown/disabled/missing/API errors, cache freshness, host names with spaces, URL normalization, duplicate/collision handling, no mutation in preview, missing monitor creation with conditions=[], explicit deletion guardrails, no unrelated deletion, same-name URL conflict, failed login, page create/update/backup failure, exact group membership and unique IDs, persisted config readback, protected slug guard, landing export exclusion and atomic writes, daily failure propagation and locks. Validate Python syntax, run repository test suite and compose config validation if available. Pin or document compatible dependencies; do not blindly upgrade. Ensure no secrets or runtime data in git diff. Tests should use dynamic inventory sizes, not production counts.

## 9. Deliverables and final report
Implement changes, not merely propose them. Provide list of files changed, architecture decisions, migration and deployment commands, test results (including skipped tests and reasons), remaining risks, and git diff summary. Clearly distinguish verified production parity from proposed hardening. Do not claim integration tests passed unless actually run. Do not commit or push unless requested. If repository differs materially, adapt conservatively and report assumptions. If exact parity cannot be established from this specification, identify the files to retrieve from production for a sanitized comparison. Never request or copy production secrets into Git.
