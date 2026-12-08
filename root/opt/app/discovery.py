"""Zabbix inventory and live trigger state."""
import fnmatch
import os
import re
import time
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urlsplit

import requests

from bridge import BridgeError, http_base

SEVERITY = dict(zip("012345", (
    "not_classified", "information", "warning", "average", "high", "disaster",
)))


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def monitor_url(base, host, service):
    return f"{base}/check/{quote(host, safe='')}/{quote(service, safe='')}"


class Inventory:
    def __init__(self, config):
        self.settings = config["zabbix"]
        self.monitoring = config["monitoring"]
        self.base = http_base(config["flask"]["base_url"])
        self.ttl = self.settings.getint("cache_ttl_seconds", 3600)
        self.only_problems = self.monitoring.getboolean("only_problem_triggers", False)
        self.rows = None
        self.timestamp = 0
        self.cache_lock = Lock()

    def rpc(self, params):
        url = self.settings["url"]
        endpoint = urlsplit(url)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
                or endpoint.query or endpoint.fragment):
            raise BridgeError("Zabbix requires a credential-free HTTPS API endpoint")
        ca = (self.settings.get("ca_bundle") or os.environ.get("REQUESTS_CA_BUNDLE")
              or os.environ.get("SSL_CERT_FILE") or requests.certs.where())
        if not Path(ca).is_file():
            raise BridgeError("Zabbix CA bundle is missing")
        try:
            response = requests.post(
                url, timeout=15, verify=ca, allow_redirects=False,
                headers={"Content-Type": "application/json-rpc",
                         "Authorization": f"Bearer {self.settings['token']}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "trigger.get", "params": params},
            )
            if response.status_code != 200:
                raise BridgeError("Zabbix returned an unexpected HTTP status")
            data = response.json()
        except (requests.RequestException, ValueError):
            raise BridgeError("Zabbix request failed") from None
        if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0"
                or data.get("id") != 1 or "error" in data or "result" not in data):
            raise BridgeError("Zabbix returned an invalid or failed RPC response")
        return data["result"]

    def triggers(self, ids=None, *, complete=False):
        fields = ("triggerid", "description", "priority", "value", "lastchange", "status", "state")
        scope = {"monitored": True, "active": True}
        if ids is not None:
            scope["triggerids"] = ids
        result = self.rpc(dict(scope, output=list(fields),
                               selectHosts=["hostid", "host", "name"],
                               expandDescription=True, sortfield="description"))
        if not isinstance(result, list):
            raise BridgeError("Zabbix returned an invalid trigger list")
        seen = set()
        for row in result:
            if (not isinstance(row, dict)
                    or any(not isinstance(row.get(field), str) for field in fields)
                    or not row["triggerid"].isdigit() or row["triggerid"] in seen
                    or not isinstance(row.get("hosts"), list) or not row["hosts"]
                    or any(not isinstance(host, dict) or any(
                        not isinstance(host.get(key), str) or not host[key]
                        for key in ("hostid", "host", "name")
                    ) for host in row["hosts"])):
                raise BridgeError("Zabbix returned incomplete or duplicate trigger metadata")
            seen.add(row["triggerid"])
        if ids is not None and not seen.issubset(ids):
            raise BridgeError("Zabbix returned unexpected trigger IDs")
        if complete and str(self.rpc(dict(scope, countOutput=True))) != str(len(result)):
            raise BridgeError("Zabbix inventory count changed or was incomplete")
        return result

    def metadata(self, fresh=False, *, complete=False):
        with self.cache_lock:
            if fresh or self.rows is None or time.time() - self.timestamp >= self.ttl:
                self.rows = self.triggers(complete=complete)
                self.timestamp = time.time()
            return self.rows

    def describe(self, trigger):
        hosts = sorted(trigger["hosts"], key=lambda host: (
            host["hostid"], host["host"], host["name"],
        ))
        host = hosts[0]
        description = trigger["description"]
        service = slugify(description)
        whitelist = self.patterns("service_whitelist")
        allowed = not whitelist or any(fnmatch.fnmatchcase(description.lower(), p) for p in whitelist)
        denied = any(fnmatch.fnmatchcase(value.lower(), pattern)
                     for pattern in self.patterns("host_denylist")
                     for value in (host["name"], host["host"], host["hostid"]))
        return {
            "host": host["name"], "zabbix_host": host["host"], "hostid": host["hostid"],
            "description": description, "service": service, "whitelisted": allowed,
            "host_denied": denied, "allowed": allowed and not denied,
            "ambiguous_hosts": [h["hostid"] for h in hosts] if len(hosts) > 1 else [],
            "triggerid": trigger["triggerid"], "priority": trigger["priority"],
            "value": trigger["value"], "value_text": {"0": "OK", "1": "PROBLEM"}.get(trigger["value"], "unknown"),
            "severity": SEVERITY.get(trigger["priority"], "unknown"),
            "status": "OK" if healthy(trigger) else "NOK",
            "url": monitor_url(self.base, host["name"], service),
        }

    def patterns(self, key):
        return [line.strip().lower() for line in self.monitoring.get(key, "").splitlines()
                if line.strip()]

    def services(self, *, reconcile=False):
        if reconcile and self.only_problems:
            raise BridgeError("Set only_problem_triggers=false before reconciliation")
        rows = self.metadata(fresh=True, complete=reconcile)
        services = [self.describe(row) for row in rows]
        allowed = [row for row in services if row["allowed"]]
        if reconcile:
            names = {monitor_name(row) for row in allowed}
            urls = {row["url"] for row in allowed}
            if not allowed or len(names) != len(allowed) or len(urls) != len(allowed):
                raise BridgeError("Empty discovery or colliding bridge monitor identities")
            aliases = {}
            for trigger in rows:
                for host in trigger["hosts"]:
                    for alias in (host["name"], host["host"], host["hostid"]):
                        aliases.setdefault((alias, slugify(trigger["description"])), set()).add(
                            trigger["triggerid"],
                        )
            if any(aliases[(row["host"], row["service"])] != {row["triggerid"]} for row in allowed):
                raise BridgeError("Ambiguous trigger match through a host alias")
            if any(not row["service"] or row["host"] in (".", "..") or "/" in row["host"] for row in allowed):
                raise BridgeError("Discovery contains a name unsupported by the check route")
        return allowed


def monitor_name(row):
    return f"{row['host']} / {row['service']}"


def healthy(row):
    return row["status"] == row["state"] == row["value"] == "0"
