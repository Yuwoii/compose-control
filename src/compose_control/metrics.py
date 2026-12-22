"""Optional figures for /api/overview. A failure gives null and a log line, never an error."""

import logging
import math

import httpx

from compose_control.models import Usage

log = logging.getLogger(__name__)

TIMEOUT = 3
NO_USAGE = Usage(used_percent=None, total_gb=None, used_gb=None)


class PrometheusClient:
    def __init__(
        self, url: str, instance: str | None, disk_mount: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._http = httpx.Client(base_url=url, timeout=TIMEOUT, transport=transport)
        self._instance = [f'instance="{instance}"'] if instance else []
        self._mount = f'mountpoint="{disk_mount}"'

    def usage(self) -> tuple[Usage, Usage]:
        """Memory and disk. The first failed query ends it, so an outage costs one timeout and not four."""
        memory = disk = NO_USAGE
        try:
            memory = self._usage("node_memory_MemAvailable_bytes", "node_memory_MemTotal_bytes")
            disk = self._usage("node_filesystem_avail_bytes", "node_filesystem_size_bytes", self._mount)
        except httpx.HTTPError as exc:
            log.warning("prometheus: query failed: %s", type(exc).__name__)
        except (ValueError, TypeError, LookupError, AttributeError):
            log.warning("prometheus: unexpected answer")
        return memory, disk

    def _usage(self, available_metric: str, total_metric: str, *labels: str) -> Usage:
        available = self._query(available_metric, *labels)
        total = self._query(total_metric, *labels)
        if available is None or not total:
            return NO_USAGE
        used = total - available
        return Usage(
            used_percent=round(used / total * 100, 1), total_gb=round(total / 1e9, 1), used_gb=round(used / 1e9, 1)
        )

    def _query(self, metric: str, *labels: str) -> float | None:
        selector = ",".join([*self._instance, *labels])
        response = self._http.get("/api/v1/query", params={"query": f"{metric}{{{selector}}}"})
        response.raise_for_status()
        series = response.json()["data"]["result"]
        if len(series) > 1:
            log.warning("prometheus: %d series for %s; set PROMETHEUS_INSTANCE to choose one", len(series), metric)
        if len(series) != 1:
            return None
        value = float(series[0]["value"][1])
        return value if math.isfinite(value) else None


class PowerClient:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None) -> None:
        self._url = url
        self._http = httpx.Client(timeout=TIMEOUT, transport=transport)

    def watts(self) -> float | None:
        try:
            response = self._http.get(self._url)
            response.raise_for_status()
            watts = response.json()["watts"]
        except (httpx.HTTPError, ValueError, TypeError, LookupError) as exc:
            log.warning("power meter: no usable answer: %s", type(exc).__name__)
            return None
        if isinstance(watts, bool) or not isinstance(watts, int | float) or not math.isfinite(watts):
            log.warning('power meter: "watts" is not a number')
            return None
        return watts


def collect_metrics(
    prometheus: PrometheusClient | None, power: PowerClient | None
) -> tuple[float | None, Usage, Usage]:
    """Watts, memory, disk."""
    memory, disk = prometheus.usage() if prometheus else (NO_USAGE, NO_USAGE)
    return power.watts() if power else None, memory, disk
