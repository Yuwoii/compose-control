from typing import Any

import httpx

from compose_control.errors import IntegrationError
from compose_control.models import DnsStats, Protection
from compose_control.settings import AdGuardSettings


class AdGuardClient:
    def __init__(self, settings: AdGuardSettings, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url=settings.url, auth=(settings.username, settings.password), timeout=10, transport=transport
        )

    def set_protection(self, enabled: bool) -> Protection:
        self._call("POST", "/control/protection", {"enabled": enabled, "duration": 0})
        return Protection(protection_enabled=enabled)

    def stats(self) -> DnsStats:
        status_answer = self._call("GET", "/control/status")
        stats_answer = self._call("GET", "/control/stats")
        try:
            status, stats = status_answer.json(), stats_answer.json()
            queries, blocked = stats.get("num_dns_queries"), stats.get("num_blocked_filtering")
            return DnsStats(
                protection_enabled=status.get("protection_enabled"),
                running=status.get("running"),
                dns_queries=queries,
                blocked=blocked,
                blocked_percent=round((blocked or 0) / queries * 100, 1) if queries else None,
                top_blocked=(stats.get("top_blocked_domains") or [])[:5],
            )
        except (ValueError, TypeError, LookupError, AttributeError) as exc:  # not JSON or not as documented
            raise IntegrationError("adguard: unexpected answer") from exc

    def flush_cache(self) -> None:
        self._call("POST", "/control/cache_clear")

    def _call(self, method: str, path: str, json: dict[str, Any] | None = None) -> httpx.Response:
        try:
            response = self._http.request(method, path, json=json)
        except httpx.HTTPError as exc:
            raise IntegrationError("adguard: not reachable") from exc
        if not response.is_success:
            raise IntegrationError(f"adguard: HTTP {response.status_code}")
        return response
