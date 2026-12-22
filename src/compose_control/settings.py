import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from compose_control.errors import ConfigError

DEFAULT_SERVICES_FILE = "/config/services.yaml"


@dataclass(frozen=True)
class AdGuardSettings:
    url: str
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    services_file: Path
    bind_host: str
    bind_port: int
    adguard: AdGuardSettings | None
    prometheus_url: str | None
    prometheus_instance: str | None
    prometheus_disk_mount: str
    power_url: str | None


def services_file(env: Mapping[str, str]) -> Path:
    """Separate from load_settings, so that the registry is also checked when the settings are wrong."""
    return Path(env.get("SERVICES_FILE") or DEFAULT_SERVICES_FILE)


def load_settings(env: Mapping[str, str]) -> Settings:
    problems: list[str] = []

    token = env.get("CONTROL_API_TOKEN", "")
    if not token:
        problems.append("CONTROL_API_TOKEN: is not set")
    elif not re.fullmatch(r"[\x21-\x7e]{32,}", token):
        problems.append("CONTROL_API_TOKEN: must be at least 32 printable ASCII characters without spaces")

    port = env.get("BIND_PORT") or "9700"
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        problems.append("BIND_PORT: must be a number from 1 to 65535")
        port = "0"

    urls = {name: _url(env, name, problems) for name in ("ADGUARD_URL", "PROMETHEUS_URL", "POWER_URL")}

    adguard = None
    names = ("ADGUARD_URL", "ADGUARD_USERNAME", "ADGUARD_PASSWORD")
    missing = [name for name in names if not env.get(name)]
    if not missing:
        adguard = AdGuardSettings(urls["ADGUARD_URL"] or "", env["ADGUARD_USERNAME"], env["ADGUARD_PASSWORD"])
    elif len(missing) < len(names):
        problems.append(f"AdGuard Home needs all of {', '.join(names)}; not set: {', '.join(missing)}")

    instance = env.get("PROMETHEUS_INSTANCE") or None
    disk_mount = env.get("PROMETHEUS_DISK_MOUNT") or "/"
    for name, value in (("PROMETHEUS_INSTANCE", instance), ("PROMETHEUS_DISK_MOUNT", disk_mount)):
        if value and re.search(r'["\\\x00-\x1f\x7f]', value):
            problems.append(f"{name}: must not contain quotes, backslashes or control characters")

    if problems:
        raise ConfigError(problems)
    return Settings(
        token=token,
        services_file=services_file(env),
        bind_host=env.get("BIND_HOST") or "127.0.0.1",
        bind_port=int(port),
        adguard=adguard,
        prometheus_url=urls["PROMETHEUS_URL"],
        prometheus_instance=instance,
        prometheus_disk_mount=disk_mount,
        power_url=urls["POWER_URL"],
    )


def _url(env: Mapping[str, str], name: str, problems: list[str]) -> str | None:
    """The messages never repeat the value: it may contain a password."""
    value = env.get(name)
    if not value:
        return None
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        problems.append(f"{name}: is not a valid URL")
        return None
    if url.scheme not in ("http", "https") or not url.host:
        problems.append(f"{name}: must start with http:// or https:// and have a host")
    elif url.userinfo:
        problems.append(f"{name}: must not contain a user name or password")
    elif url.port is not None and not 1 <= url.port <= 65535:
        problems.append(f"{name}: must have a port from 1 to 65535")
    return value
