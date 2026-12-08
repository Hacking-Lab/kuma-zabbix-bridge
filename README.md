# Kuma Zabbix Bridge

The bridge discovers Zabbix triggers and exposes live HTTP checks for Uptime Kuma. The local reconciliation commands synchronize monitor inventory, manage a single dedicated status page, and refresh the landing directory. The application is under [root/opt/app](root/opt/app). See the [operations runbook](OPERATIONS.md) for migration, verification, backup, and rollback.

## Local setup

Copy the example when the deployment has no configuration. Existing installations should merge the new fields into their existing configuration.

```sh
mkdir -p config
cp -n root/opt/app/config.example.ini config/config.ini
# Configure Zabbix, Kuma, and the deployment's CA before starting.
docker compose up -d --build
curl --fail http://127.0.0.1:8080/health
docker compose exec -T -w /opt/app kuma-zabbix-bridge /opt/venv/bin/python daily-sync.py --preview
```

The standalone Compose file publishes only to loopback. Place Kuma on a Docker network that can resolve the bridge at the configured `base_url`. The [Traefik example](kuma-zabbix-bridge-setup-with-kuma-and-traefik/docker-compose.yml) expects an existing `transit` network and a `compass-ip-whitelist@file` middleware configured for the deployment. Copy the same template to the example directory's `config/config.ini` for that stack.

## HTTP interface

| Route | Behavior |
| --- | --- |
| `GET /health` | HTTP 200 for process liveness. |
| `GET /cache` | Bearer-protected discovery cache metadata. |
| `GET /services` | Bearer-protected filtered inventory, freshly fetched. |
| `GET /debug/triggers` | Bearer-protected fresh trigger and filter diagnostics. Use `?failed_only=true` to show only unhealthy triggers. |
| `GET /check/<hostname>/<service>` | HTTP 200 for a known healthy match, 404 for a missing discovery match, and 503 for a problem, unknown, disabled, disappeared or changed match, or upstream failure. |
| `/sync-kuma-preview`, `POST /sync-kuma` | HTTP 410 with CLI migration guidance. |

Send the configured `[kuma] sync_token` in the `Authorization: Bearer …` header for diagnostics. Keep all bridge endpoints on trusted network paths. The discovery cache defaults to 3,600 seconds. Checks reuse the trigger IDs from discovery and request current state on every poll, including recovery. Newly added or renamed triggers enter the check index on refresh or cache expiry.

## Tests

Python 3.9 or newer and the requirements in [requirements.txt](root/opt/app/requirements.txt) are needed. The Kuma Socket.IO workarounds target client 1.2.1 with Kuma 2. Tests use mocked services.

```sh
python3 -m venv .venv
.venv/bin/pip install -r root/opt/app/requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q root/opt/app tests
docker compose config --quiet
docker compose -f kuma-zabbix-bridge-setup-with-kuma-and-traefik/docker-compose.yml config --quiet
```

## Direct Zabbix diagnostics

For an authorized diagnostic session, set `ZABBIX_URL`, `ZABBIX_CA_BUNDLE` and `ZABBIX_TOKEN` privately. `apiinfo.version` requires no bearer token. Other troubleshooting methods include `host.get`, `service.get`, `item.get` and `trigger.get`. For example:

```sh
curl --fail-with-body --silent --show-error --cacert "$ZABBIX_CA_BUNDLE" "$ZABBIX_URL" \
  -H 'Content-Type: application/json-rpc' \
  --data-raw '{"jsonrpc":"2.0","method":"apiinfo.version","params":{},"id":1}'
```

Use the bridge's Bearer-protected debug route to inspect its trigger selection and whitelist decisions.
