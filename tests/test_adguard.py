import json

import httpx
import pytest
from conftest import AUTH
from fastapi.testclient import TestClient

from compose_control.adguard import AdGuardClient
from compose_control.settings import AdGuardSettings

STATUS = {"protection_enabled": True, "running": True, "version": "v1"}
STATS = {
    "num_dns_queries": 3000,
    "num_blocked_filtering": 1000,
    "top_blocked_domains": [{f"ads{i}.example.com": 100 - i} for i in range(8)],
}
ROUTES = [("POST", "pause"), ("POST", "resume"), ("GET", "stats"), ("POST", "flush-cache")]


class AdGuard:
    def __init__(self):
        self.answers = {"/control/status": STATUS, "/control/stats": STATS}
        self.requests = []
        self.failure = None

    def __call__(self, request):
        self.requests.append(request)
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure:
            return self.failure
        return httpx.Response(200, json=self.answers.get(request.url.path, {}))


@pytest.fixture
def adguard():
    return AdGuard()


@pytest.fixture
def client(make_app, adguard):
    settings = AdGuardSettings("http://adguard.example.com:3000", "admin", "hunter2")
    return TestClient(make_app(adguard=AdGuardClient(settings, httpx.MockTransport(adguard))), headers=AUTH)


@pytest.mark.parametrize(("action", "enabled"), [("pause", False), ("resume", True)])
def test_protection(client, adguard, action, enabled):
    assert client.post(f"/api/dns/{action}").json() == {"protection_enabled": enabled}
    [request] = adguard.requests
    assert (request.method, str(request.url)) == ("POST", "http://adguard.example.com:3000/control/protection")
    assert json.loads(request.content) == {"enabled": enabled, "duration": 0}
    assert set(request.extensions["timeout"].values()) == {10}
    assert request.headers["authorization"] == httpx.BasicAuth("admin", "hunter2")._auth_header


def test_flush_cache(client, adguard):
    assert client.post("/api/dns/flush-cache").json() == {"ok": True}
    assert [(r.method, r.url.path) for r in adguard.requests] == [("POST", "/control/cache_clear")]


def test_stats(client):
    assert client.get("/api/dns/stats").json() == {
        "protection_enabled": True,
        "running": True,
        "dns_queries": 3000,
        "blocked": 1000,
        "blocked_percent": 33.3,
        "top_blocked": STATS["top_blocked_domains"][:5],
    }


def test_stats_without_queries(client, adguard):
    adguard.answers = {"/control/status": {}, "/control/stats": {"num_dns_queries": 0, "top_blocked_domains": None}}
    assert client.get("/api/dns/stats").json() == {
        "protection_enabled": None,
        "running": None,
        "dns_queries": 0,
        "blocked": None,
        "blocked_percent": None,
        "top_blocked": [],
    }


@pytest.mark.parametrize(
    "stats",
    [
        [],
        None,
        {"num_dns_queries": "many"},
        {"num_dns_queries": [1]},
        {"top_blocked_domains": [{"a": "b"}]},
        {"top_blocked_domains": {"a": 1}},
    ],
)
def test_stats_of_another_shape(client, adguard, stats):
    adguard.answers["/control/stats"] = stats
    answer = client.get("/api/dns/stats")
    assert (answer.status_code, answer.json()) == (502, {"detail": "adguard: unexpected answer"})


def test_stats_that_are_not_json(client, adguard):
    adguard.failure = httpx.Response(200, text="<html>")
    assert client.get("/api/dns/stats").json() == {"detail": "adguard: unexpected answer"}


@pytest.mark.parametrize(("method", "route"), ROUTES)
@pytest.mark.parametrize(
    ("failure", "text"),
    [
        (httpx.Response(403, text="hunter2"), "adguard: HTTP 403"),
        (httpx.Response(302, headers={"Location": "http://elsewhere.example.com/"}), "adguard: HTTP 302"),
        (httpx.ConnectError("http://adguard.example.com"), "adguard: not reachable"),
        (httpx.ReadTimeout("slow"), "adguard: not reachable"),
    ],
)
def test_failures(client, adguard, method, route, failure, text):
    adguard.failure = failure
    answer = client.request(method, f"/api/dns/{route}")
    assert (answer.status_code, answer.json()) == (502, {"detail": text})
    assert {request.url.host for request in adguard.requests} == {"adguard.example.com"}


@pytest.mark.parametrize(("method", "route"), ROUTES)
def test_not_configured(make_app, method, route):
    answer = TestClient(make_app(), headers=AUTH).request(method, f"/api/dns/{route}")
    assert (answer.status_code, answer.json()) == (501, {"detail": "adguard is not configured"})
