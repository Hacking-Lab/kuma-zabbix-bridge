"""Shared configuration, API clients and process locks."""
import configparser
import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from uptime_kuma_api import MonitorType, UptimeKumaApi

APP_DIR = Path(__file__).resolve().parent
PAGE_SLUG = "zabbix-infrastructure"
MUTATION_LOCK_ENV = "KZB_MUTATION_LOCK_FD"


class BridgeError(RuntimeError):
    """An error whose message is safe to include in operational logs."""


def read_config():
    config = configparser.ConfigParser(interpolation=None)
    if not config.read(APP_DIR / "config.ini"):
        raise BridgeError("Missing config.ini beside the application scripts")
    return config


def http_base(value, *, https_only=False):
    value = value.rstrip("/")
    parts = urlsplit(value)
    port = parts.port
    if (any(char.isspace() for char in value) or port == 0 or parts.scheme not in ({"https"} if https_only else {"http", "https"})
            or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or parts.path):
        raise BridgeError("Expected an HTTP base URL without credentials or a path")
    return value


@contextmanager
def lock(name):
    directory = APP_DIR / "runtime"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"{name}.lock"
    inherited = os.environ.get(MUTATION_LOCK_ENV) if name == "mutation" else None
    if inherited is not None:
        fd = int(inherited)
        if not os.path.samestat(os.fstat(fd), path.stat()):
            raise BridgeError("Invalid inherited mutation lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BridgeError("Another mutation operation holds the lock") from None
        yield fd
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BridgeError(f"Another {name} operation holds the lock") from None
        yield fd


@contextmanager
def kuma_client(config):
    settings = config["kuma"]
    if not settings.getboolean("enabled", fallback=False):
        raise BridgeError("Kuma operations are disabled")
    url = http_base(settings["url"])
    if any(settings.get(key, "") in ("", "REPLACE_ME") for key in ("username", "password")):
        raise BridgeError("Configure Kuma credentials before connecting")
    try:
        with UptimeKumaApi(url, timeout=settings.getfloat("api_timeout", 60)) as api:
            login = api.login(settings["username"], settings["password"])
            if not isinstance(login, dict) or login.get("ok") is False or login.get("tokenRequired") is True:
                raise BridgeError("Kuma login failed")
            yield api
    except BridgeError:
        raise
    except Exception:
        raise BridgeError("Kuma connection, authentication or API operation failed") from None


def response_dict(response):
    if not isinstance(response, dict) or response.get("ok") is False:
        raise BridgeError("Kuma rejected the operation or returned an invalid response")
    return response


def page_config(api, slug):
    config = response_dict(api._call("getStatusPage", slug)).get("config")
    if not isinstance(config, dict) or config.get("slug") != slug:
        raise BridgeError("Kuma returned invalid status-page configuration")
    return config


def add_monitor(api, settings, entry, marker):
    data = api._build_monitor_data(
        type=MonitorType.HTTP, name=entry["name"], url=entry["url"],
        description=marker, method="GET",
        interval=settings.getint("monitor_interval", 300),
        retryInterval=settings.getint("monitor_retry_interval", 60),
        maxretries=settings.getint("monitor_max_retries", 3),
        accepted_statuscodes=["200-299"], timeout=48,
        maxredirects=10, ignoreTls=False,
    )
    data["conditions"] = []
    result = response_dict(api._call("add", data))
    monitor_id = result.get("monitorID")
    if type(monitor_id) is not int or monitor_id < 1:
        raise BridgeError("Kuma did not confirm the new monitor ID")
    return {"monitorID": monitor_id}
