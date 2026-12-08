"""Plan and apply changes to validated bridge monitors."""
import hashlib
import re
import time
from urllib.parse import unquote, urlsplit

from bridge import BridgeError, add_monitor, kuma_client, lock, read_config, response_dict
from discovery import Inventory, monitor_name, monitor_url


def normalized_url(url):
    parts = urlsplit(url)
    if parts.username is not None or "?" in url or "#" in url:
        raise ValueError("Unexpected URL components")
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, parts.hostname, port, tuple(
        unquote(segment, errors="strict") for segment in parts.path.split("/")
    )


def equivalent(actual, expected):
    try:
        return isinstance(actual, str) and normalized_url(actual) == normalized_url(expected)
    except ValueError:
        return False


def marker(name, url):
    identity = repr((name, normalized_url(url))).encode()
    return "Managed by kuma-zabbix-bridge v1: " + hashlib.sha256(identity).hexdigest()


def monitor_index(monitors):
    if not isinstance(monitors, list):
        raise BridgeError("Invalid Kuma monitor inventory")
    index = {}
    ids = set()
    for monitor in monitors:
        if not isinstance(monitor, dict):
            raise BridgeError("Invalid Kuma monitor")
        monitor_id, name = monitor.get("id"), monitor.get("name")
        if type(monitor_id) is not int or monitor_id < 1 or not isinstance(name, str) or not name:
            raise BridgeError("Incomplete Kuma monitor identity")
        if name in index or monitor_id in ids:
            raise BridgeError("Duplicate names or IDs in Kuma monitor inventory")
        index[name] = monitor
        ids.add(monitor_id)
    return index


def matching_monitor(index, name, url):
    monitor = index.get(name)
    if monitor is not None and (monitor.get("type") != "http" or not equivalent(monitor.get("url"), url)):
        raise BridgeError("Same-name monitor has the wrong URL or type")
    return monitor


def deletion_candidates(index, expected, base):
    candidates = []
    for name, monitor in index.items():
        if name in expected or not str(monitor.get("description", "")).startswith(
            "Managed by kuma-zabbix-bridge v1: "
        ):
            continue
        host, separator, service = name.rpartition(" / ")
        url = monitor_url(base, host, service)
        if (not host or not separator or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", service)
                or monitor.get("description") != marker(name, url)):
            raise BridgeError("Ambiguous ownership of a marked monitor")
        matching_monitor(index, name, url)
        candidates.append({"id": monitor["id"], "name": name, "url": url})
    return candidates


def reconcile(config=None, *, apply=False, delete=False):
    started = time.monotonic()
    summary = dict(dry_run=not apply, delete_missing=delete, discovered=0,
                   created=[], existing=[], failed=[], deleted=[], would_delete=[])
    try:
        if delete and not apply:
            raise BridgeError("--delete-missing requires --apply")
        if config is None:
            config = read_config()
        with lock("mutation"):
            inventory = Inventory(config)
            services = inventory.services(reconcile=True)
            summary["discovered"] = len(services)
            summary["ambiguous_host_count"] = sum(bool(row["ambiguous_hosts"]) for row in services)
            expected = {monitor_name(row): row["url"] for row in services}
            with kuma_client(config) as api:
                index = monitor_index(api.get_monitors())
                missing = []
                for name, url in expected.items():
                    entry = {"name": name, "url": url}
                    try:
                        monitor = matching_monitor(index, name, url)
                    except BridgeError as error:
                        summary["failed"].append(dict(entry, error=str(error)))
                        continue
                    if monitor is None:
                        missing.append(entry)
                    else:
                        summary["existing"].append(entry)
                candidates = deletion_candidates(index, expected, inventory.base)
                summary["would_delete"] = candidates
                if delete and candidates:
                    from status_pages import protected_monitor_ids

                    limit = max(1, len(expected) // 10)
                    if len(candidates) > min(10, limit):
                        raise BridgeError("Deletion exceeds the guardrail of 10 monitors or 10% of inventory")
                    if protected_monitor_ids(api, config) & {item["id"] for item in candidates}:
                        raise BridgeError("Deletion would remove a status-page assignment")
                if not summary["failed"]:
                    for entry in missing:
                        try:
                            result = add_monitor(api, config["kuma"], entry, marker(
                                entry["name"], entry["url"],
                            )) if apply else "DRY_RUN"
                            if apply and result["monitorID"] in {m["id"] for m in index.values()}:
                                raise BridgeError("Kuma returned an already assigned monitor ID")
                            if apply:
                                index[entry["name"]] = {"id": result["monitorID"]}
                            summary["created"].append(dict(entry, result=result))
                        except Exception:
                            summary["failed"].append(dict(entry, error="Kuma monitor creation failed"))
                    if delete and not summary["failed"]:
                        for item in candidates:
                            response_dict(api.delete_monitor(item["id"]))
                            summary["deleted"].append(item)
                            summary["would_delete"].remove(item)
    except BridgeError as error:
        summary["failed"].append({"error": str(error)})
    except Exception:
        summary["failed"].append({"error": "Monitor reconciliation failed"})
    for key in ("created", "existing", "failed", "deleted", "would_delete"):
        summary[f"{key}_count"] = len(summary[key])
    summary["status"] = "NOK" if summary["failed"] else "OK"
    summary["http_status"] = 500 if summary["failed"] else 200
    summary["duration_seconds"] = round(time.monotonic() - started, 3)
    return summary
