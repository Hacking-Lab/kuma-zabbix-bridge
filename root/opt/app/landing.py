"""Build and atomically publish the landing-page directory."""
import json
import os
import tempfile
from datetime import datetime, timezone
from urllib.parse import quote

from bridge import APP_DIR, PAGE_SLUG, BridgeError, http_base, kuma_client, lock, page_config
from status_pages import page_slugs


def atomic_json(destination, payload):
    destination.parent.mkdir(mode=0o755, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".status_pages-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            # The landing server may run as a different user in the shared volume.
            os.fchmod(handle.fileno(), 0o644)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def refresh(config):
    base = http_base(config["kuma"]["public_url"], https_only=True)
    include = config.getboolean("landing", "include_infrastructure", fallback=False)
    if include and not config.getboolean("status_page", "protected_deployment", fallback=False):
        raise BridgeError("Infrastructure export requires a protected deployment")
    pages = []
    with lock("mutation"):
        with kuma_client(config) as api:
            for slug in page_slugs(api):
                if slug == PAGE_SLUG and not include:
                    continue
                page = page_config(api, slug)
                if type(page.get("published")) is not bool:
                    raise BridgeError("Invalid Kuma publication state")
                if not page["published"]:
                    continue
                title = page.get("title")
                if not isinstance(title, str) or not title.strip():
                    raise BridgeError("Invalid Kuma status-page title")
                url = f"{base}/status/{quote(slug, safe='')}"
                pages.append(dict(title=title, slug=slug, url=url, kuma_url=base))
        pages.sort(key=lambda p: (p["title"].casefold(), p["slug"]))
        atomic_json(APP_DIR / "data" / "status_pages.json", dict(
            generated_at=datetime.now(timezone.utc).isoformat(), pages=pages,
        ))
    return len(pages)
