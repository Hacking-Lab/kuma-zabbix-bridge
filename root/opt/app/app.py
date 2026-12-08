#!/usr/bin/env python3
"""HTTP check service. Reconciliation runs through the local CLI."""
import hmac
from functools import wraps

from flask import Flask, jsonify, request

from bridge import BridgeError, read_config
from discovery import Inventory, SEVERITY, healthy, slugify


def create_app(config=None):
    if config is None:
        config = read_config()
    app = Flask(__name__)
    inventory = Inventory(config)

    def trusted():
        token = config["kuma"].get("sync_token", "")
        return bool(token and token != "REPLACE_ME" and hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode(),
        ))

    def diagnostic(func):
        @wraps(func)
        def guarded():
            if not trusted():
                return jsonify(status="NOK", error="Unauthorized"), 401
            return func()
        return guarded

    @app.errorhandler(BridgeError)
    def upstream_error(error):
        return jsonify(status="NOK", error=str(error)), 503

    @app.get("/health")
    def health():
        return jsonify(status="OK")

    @app.get("/cache")
    @diagnostic
    def cache_info():
        return jsonify(cached_triggers=len(inventory.rows or []),
                       cache_timestamp=inventory.timestamp, cache_ttl=inventory.ttl)

    @app.get("/services")
    @diagnostic
    def services():
        return jsonify(inventory.services())

    @app.get("/debug/triggers")
    @diagnostic
    def debug_triggers():
        rows = inventory.metadata(fresh=True)
        problems = request.args.get("failed_only", "").lower() == "true"
        return jsonify([inventory.describe(row) for row in rows if not problems or not healthy(row)])

    @app.get("/check/<hostname>/<service>")
    def check_service(hostname, service):
        def matches(row):
            return slugify(row["description"]) == service.lower().strip() and any(
                hostname in (host["name"], host["host"], host["hostid"])
                for host in row["hosts"]
            )

        metadata = [row for row in inventory.metadata() if matches(row)]
        if not metadata:
            return jsonify(status="NOK", error="Trigger not found in Zabbix"), 404
        ids = {row["triggerid"] for row in metadata}
        rows = inventory.triggers(sorted(ids))
        if {row["triggerid"] for row in rows} != ids or not all(map(matches, rows)):
            return jsonify(status="NOK", error="Trigger missing, inactive or changed"), 503
        first = inventory.describe(rows[0])
        ok = all(map(healthy, rows))
        return jsonify(
            status="OK" if ok else "NOK", host=first["host"], zabbix_host=first["zabbix_host"],
            hostid=first["hostid"], service=service,
            matched_triggers=[dict(
                triggerid=row["triggerid"], description=row["description"], value=row["value"],
                priority=row["priority"], severity=SEVERITY.get(row["priority"], "unknown"),
                value_text={"0": "OK", "1": "PROBLEM"}.get(row["value"], "unknown"),
                lastchange=row["lastchange"],
            ) for row in rows],
        ), 200 if ok else 503

    @app.route("/sync-kuma-preview", methods=["GET", "POST"])
    @app.post("/sync-kuma")
    def retired_sync():
        return jsonify(status="NOK", error="Use the local sync-kuma.py CLI"), 410

    return app


if __name__ == "__main__":
    settings = read_config()
    create_app(settings).run(host=settings["flask"].get("host", "0.0.0.0"),
                             port=settings["flask"].getint("port", 8080))
