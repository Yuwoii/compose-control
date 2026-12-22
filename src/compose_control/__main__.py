import logging
import os
import sys
from collections.abc import Sequence

from compose_control.adguard import AdGuardClient
from compose_control.api import create_app
from compose_control.docker_adapter import DockerAdapter
from compose_control.errors import ConfigError
from compose_control.metrics import PowerClient, PrometheusClient
from compose_control.orchestrator import Orchestrator, ServiceManager
from compose_control.registry import ServiceEntry, load_registry
from compose_control.server import serve
from compose_control.settings import Settings, load_settings, services_file


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs every request with its URL
    try:
        settings, registry = _load_config()
        adapters = _create_adapters(registry, settings.services_file.name)
    except ConfigError as exc:
        print(*exc.problems, sep="\n", file=sys.stderr)
        return 2
    app = create_app(
        token=settings.token,
        services=ServiceManager(registry, adapters),
        adguard=AdGuardClient(settings.adguard) if settings.adguard else None,
        prometheus=PrometheusClient(
            settings.prometheus_url, settings.prometheus_instance, settings.prometheus_disk_mount
        )
        if settings.prometheus_url
        else None,
        power=PowerClient(settings.power_url) if settings.power_url else None,
    )
    serve(app, settings.bind_host, settings.bind_port)
    return 0


def _load_config() -> tuple[Settings, tuple[ServiceEntry, ...]]:
    """Checks both sources before it gives up, so that one start shows every problem."""
    problems: list[str] = []
    try:
        settings = load_settings(os.environ)
    except ConfigError as exc:
        problems += exc.problems
    try:
        registry = load_registry(services_file(os.environ))
    except ConfigError as exc:
        problems += exc.problems
    if problems:
        raise ConfigError(problems)
    return settings, registry


def _create_adapters(registry: Sequence[ServiceEntry], registry_name: str) -> dict[str, Orchestrator]:
    kinds = {entry.kind for entry in registry}
    adapters: dict[str, Orchestrator] = {}
    if "docker" in kinds:
        adapters["docker"] = DockerAdapter()
    if "k8s" in kinds:
        try:
            from compose_control.k8s_adapter import KubernetesAdapter
        except ImportError as exc:
            raise ConfigError(
                [
                    f'{registry_name} uses kind "k8s", but the kubernetes package is not installed: '
                    "pip install '.[kubernetes]'"
                ]
            ) from exc
        adapters["k8s"] = KubernetesAdapter.from_environment()
    return adapters


if __name__ == "__main__":
    sys.exit(main())
