"""Dedicated status page management and verified backups."""
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from bridge import (APP_DIR, PAGE_SLUG, BridgeError, http_base, kuma_client, lock,
                    page_config, response_dict)
from discovery import Inventory, monitor_name
from reconciliation import matching_monitor, monitor_index

BACKUP_NAME = re.compile(r"zabbix-infrastructure-\d{8}-\d{6}-\d{6}\.json")


def page_slugs(api):
    pages = api.get_status_pages()
    if not isinstance(pages, list):
        raise BridgeError("Invalid Kuma status-page inventory")
    slugs = []
    for page in pages:
        slug = page.get("slug") if isinstance(page, dict) else None
        if not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", slug) or slug in slugs:
            raise BridgeError("Invalid or duplicate status-page slug")
        slugs.append(slug)
    return slugs


def public_page(config, slug):
    settings = config["kuma"]
    url = http_base(settings["url"])
    response = requests.get(f"{url}/api/status-page/{quote(slug, safe='')}",
                            timeout=settings.getfloat("api_timeout", 60), allow_redirects=False)
    if response.status_code != 200:
        raise BridgeError("Kuma public status-page read failed")
    page = response_dict(response.json())
    if not isinstance(page.get("config"), dict) or page["config"].get("slug") != slug:
        raise BridgeError("Invalid Kuma public status-page configuration")
    group_signature(page.get("publicGroupList"))
    return page


def group_signature(groups):
    if not isinstance(groups, list):
        raise BridgeError("Invalid status-page group list")
    seen = set()
    signature = []
    names = set()
    for group in groups:
        if (not isinstance(group, dict) or not isinstance(group.get("name"), str)
                or group["name"] in names or not isinstance(group.get("monitorList"), list)):
            raise BridgeError("Invalid status-page group")
        names.add(group["name"])
        ids = []
        for monitor in group["monitorList"]:
            monitor_id = monitor.get("id") if isinstance(monitor, dict) else None
            if type(monitor_id) is not int or monitor_id < 1 or monitor_id in seen:
                raise BridgeError("Invalid or duplicate status-page monitor ID")
            seen.add(monitor_id)
            ids.append(monitor_id)
        signature.append((group["name"], tuple(ids)))
    return signature


def group_ids(groups):
    ids = {group["name"]: group.get("id") for group in groups}
    if (any(type(group_id) is not int or group_id < 1 for group_id in ids.values())
            or len(set(ids.values())) != len(ids)):
        raise BridgeError("Invalid or duplicate status-page group IDs")
    return ids


def hides_urls(groups):
    return all(
        monitor.get("sendUrl") in (False, 0) and "url" not in monitor
        for group in groups for monitor in group["monitorList"]
    )


def protected_monitor_ids(api, config):
    monitor_ids = set()
    for slug in page_slugs(api):
        groups = public_page(config, slug)["publicGroupList"]
        for _, ids in group_signature(groups):
            monitor_ids.update(ids)
    return monitor_ids


def backup(config, page):
    directory = APP_DIR / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise BridgeError("Status-page backup directory must be private")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    destination = directory / f"{PAGE_SLUG}-{stamp}.json"
    data = json.dumps({"socket_config": config, "public_page": page}, ensure_ascii=False, indent=2)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        destination.unlink()
        raise
    return destination


def prune_backups(directory, retain):
    files = sorted(path for path in directory.iterdir()
                   if BACKUP_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file())
    for path in files[:-retain]:
        path.unlink()


def desired_groups(services, index, require_existing):
    by_host = defaultdict(list)
    missing = 0
    for service in services:
        monitor = matching_monitor(index, monitor_name(service), service["url"])
        if monitor is None:
            missing += 1
        monitor_type = monitor["type"] if monitor else "http"
        by_host[service["host"]].append(dict(
            id=monitor["id"] if monitor else None, name=service["service"],
            sendUrl=False, type=getattr(monitor_type, "value", monitor_type),
        ))
    if missing and require_existing:
        raise BridgeError("Expected Kuma monitors are missing. Run monitor sync first")
    groups = [
        dict(name=host, weight=weight, monitorList=sorted(by_host[host], key=lambda m: m["name"].casefold()))
        for weight, host in enumerate(sorted(by_host, key=lambda h: (h.casefold(), h)), 1)
    ]
    return groups, missing


def reconcile_page(config, apply=False, *, include_plan=False):
    settings = config["status_page"]
    slug = settings.get("slug", PAGE_SLUG)
    if slug != PAGE_SLUG:
        raise BridgeError("Only zabbix-infrastructure can be managed")
    if apply and not settings.getboolean("protected_deployment", False):
        raise BridgeError("Verify access controls and set protected_deployment=true before applying")
    retain = settings.getint("backup_retention", 30)
    if not 1 <= retain <= 365:
        raise BridgeError("backup_retention must be between 1 and 365")
    changes = dict(slug=slug, title=settings.get("title", "Zabbix Infrastructure Monitoring"),
                   description=settings.get("description", ""),
                   published=settings.getboolean("published", True),
                   autoRefreshInterval=settings.getint("auto_refresh_interval", 300),
                   showTags=False, showPoweredBy=False, showCertificateExpiry=False)
    with lock("mutation"):
        services = Inventory(config).services(reconcile=True)
        with kuma_client(config) as api:
            desired, missing = desired_groups(services, monitor_index(api.get_monitors()), apply)
            exists = slug in page_slugs(api)
            counts = dict(groups=len(desired), assignments=len(services), missing_monitors=missing)
            if not apply:
                result = dict(counts, action="preview-update" if exists else "preview-create")
                if include_plan:
                    result["planned_groups"] = desired
                return result
            snapshot = None
            if exists:
                current = page_config(api, slug)
                page = public_page(config, slug)
                old_groups = page["publicGroupList"]
            else:
                response_dict(api.add_status_page(slug, changes["title"]))
                current = page_config(api, slug)
                old_groups = []
            if not current.get("analyticsType"):
                changes.update(analyticsType=None, analyticsId=None, analyticsScriptUrl=None)
            expected = group_signature(desired)
            old_ids = group_ids(old_groups)
            if (exists and group_signature(old_groups) == expected
                    and all(current.get(key) == value for key, value in changes.items())
                    and hides_urls(old_groups)):
                return dict(counts, action="unchanged")
            if exists:
                try:
                    snapshot = backup(current, page)
                except (OSError, ValueError, TypeError):
                    raise BridgeError("Could not write the status-page backup") from None
            for group in desired:
                if group["name"] in old_ids:
                    group["id"] = old_ids[group["name"]]
            icon = current.get("icon") or ""
            result = response_dict(api._call("saveStatusPage", (
                slug, dict(current, **changes), icon, desired,
            )))
            returned = result.get("publicGroupList")
            if group_signature(returned) != expected:
                raise BridgeError("Kuma save response contains unexpected group membership")
            returned_ids = group_ids(returned)
            if any(returned_ids[name] != old_ids[name] for name in returned_ids.keys() & old_ids.keys()):
                raise BridgeError("Kuma changed an existing status-page group ID")
            stored = page_config(api, slug)
            if (any(stored.get(key) != value for key, value in changes.items())
                    or (stored.get("icon") or "") != icon):
                raise BridgeError("Persisted status-page config differs from request; verify publication and icon")
            groups = public_page(config, slug)["publicGroupList"]
            if (group_signature(groups) != expected or group_ids(groups) != returned_ids
                    or not hides_urls(groups)):
                raise BridgeError("Persisted status-page assignments differ from request")
            if snapshot:
                prune_backups(snapshot.parent, retain)
            return dict(counts, action="updated" if exists else "created",
                        backup=snapshot.name if snapshot else None)
