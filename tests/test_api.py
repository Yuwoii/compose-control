import asyncio
import logging
import threading

import httpx
import pytest
from conftest import AUTH, REGISTRY
from fakes.docker import api_error
from fastapi.testclient import TestClient

from compose_control.errors import BackendDenied, BackendUnavailable
from compose_control.orchestrator import make_status
from compose_control.registry import ServiceEntry


class Backend:
    """An adapter that raises the given error, or reports every service as running."""

    def __init__(self, error=None):
        self.error = error
        self.asked = []

    def status(self, entry):
        self.asked.append(entry.name)
        if self.error:
            raise self.error
        return make_status(entry, "running")


def entry(name, kind="docker"):
    return ServiceEntry(name=name, kind=kind, ref="apps/x" if kind == "k8s" else "xx", label=name)


@pytest.fixture
def client_for(make_app):
    return lambda *args, **kwargs: TestClient(make_app(*args, **kwargs), headers=AUTH)


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True}


def test_list_has_every_field_in_registry_order(client, docker):
    docker.add("web", image="nginx:1.29", status="exited")
    del docker.containers["web-db"]
    assert client.get("/api/services").json() == {
        "services": [
            {
                "name": "web",
                "label": "Website",
                "group": "apps",
                "kind": "docker",
                "state": "exited",
                "health": "none",
                "uptime_seconds": None,
                "image": "nginx:1.29",
                "message": None,
            },
            {
                "name": "database",
                "label": "database",
                "group": "other",
                "kind": "docker",
                "state": "missing",
                "health": "none",
                "uptime_seconds": None,
                "image": None,
                "message": "container 'web-db' not found",
            },
        ]
    }


def test_one_service(client):
    status = client.get("/api/services/database").json()
    assert (status["name"], status["state"], status["image"]) == ("database", "running", "postgres:18")
    assert status["uptime_seconds"] > 0


def test_container_environment_is_never_returned(client):
    assert "container-secret" not in client.get("/api/services").text


@pytest.mark.parametrize(("action", "state"), [("stop", "exited"), ("start", "running"), ("restart", "running")])
def test_actions(client, docker, caplog, action, state):
    caplog.set_level(logging.INFO, logger="compose_control")
    answer = client.post(f"/api/services/database/{action}")
    assert caplog.messages == [f"{action} database (docker web-db)"]
    assert answer.json() == {"ok": True, "service": "database", "action": action}
    assert docker.state("web-db") == state
    assert [(method, ref) for method, ref, _ in docker.calls] == [(action, "web-db")]


def test_logs(client, docker):
    assert client.get("/api/services/web/logs").json() == {"service": "web", "logs": docker.output.decode()}
    client.get("/api/services/web/logs?tail=2000")
    assert [options["tail"] for _, _, options in docker.calls] == [200, 2000]


@pytest.mark.parametrize("tail", ["0", "2001", "all", ""])
def test_bad_tail(client, docker, tail):
    answer = client.get(f"/api/services/web/logs?tail={tail}")
    assert answer.status_code == 422
    assert isinstance(answer.json()["detail"], list)
    assert docker.calls == []


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", ""), ("GET", "/logs"), ("POST", "/restart"), ("POST", "/start"), ("POST", "/stop")],
)
def test_only_registry_names_work(client, docker, method, path):
    docker.add("other")
    for name in ("other", "web-db"):  # containers that exist; "web-db" is a ref, not a name
        answer = client.request(method, f"/api/services/{name}{path}")
        assert (answer.status_code, answer.json()) == (404, {"detail": f"unknown service '{name}'"})
    assert docker.calls == docker.inspected == []


def test_unknown_action_and_wrong_method(client, docker):
    assert client.post("/api/services/web/kill").status_code == 404
    assert client.get("/api/services/web/stop").status_code == 405
    assert client.get("/api/services/").status_code == 404  # no redirect
    assert docker.calls == []


@pytest.mark.parametrize(
    ("error", "status"), [(api_error(409, "is paused"), 409), (api_error(403), 502), (api_error(502), 503)]
)
def test_backend_errors(client, docker, error, status):
    docker.error = error
    for method, path in (("POST", "restart"), ("POST", "start"), ("POST", "stop"), ("GET", "logs")):
        answer = client.request(method, f"/api/services/web/{path}")
        assert answer.status_code == status
        assert answer.json()["detail"].startswith("docker: ")
    # A status is not an error: the reason is in the message.
    answer = client.get("/api/services/web")
    assert (answer.status_code, answer.json()["state"]) == (200, "unknown")
    assert answer.json()["message"].startswith("docker: ")


def test_a_dead_backend_is_asked_once_and_the_other_still_works(client_for):
    docker, k8s = Backend(BackendUnavailable("docker: down")), Backend()
    registry = [entry("a"), entry("b", "k8s"), entry("c"), entry("d", "k8s"), entry("e")]
    services = client_for(registry, {"docker": docker, "k8s": k8s}).get("/api/services").json()["services"]
    assert [(s["name"], s["state"]) for s in services] == [
        ("a", "unknown"),
        ("b", "running"),
        ("c", "unknown"),
        ("d", "running"),
        ("e", "unknown"),
    ]
    assert {s["message"] for s in services if s["state"] == "unknown"} == {"docker: down"}
    assert docker.asked == ["a"]
    assert k8s.asked == ["b", "d"]


def test_a_refused_entry_does_not_hide_the_others(client_for):
    backend = Backend(BackendDenied("no"))
    client_for([entry("a"), entry("b")], {"docker": backend}).get("/api/services")
    assert backend.asked == ["a", "b"]


def test_healthz_answers_while_every_worker_thread_is_blocked(make_app):
    release = threading.Event()
    busy = threading.Semaphore(0)

    class Slow(Backend):
        def status(self, entry):
            busy.release()
            release.wait(20)
            return super().status(entry)

    app = make_app(adapters={"docker": Slow()})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test", headers=AUTH) as http:
            blocked = [asyncio.create_task(http.get("/api/services/web")) for _ in range(60)]
            try:
                for _ in range(40):  # the size of the thread pool
                    while not busy.acquire(blocking=False):
                        await asyncio.sleep(0.01)
                answer = await asyncio.wait_for(http.get("/healthz"), 5)
            finally:
                release.set()
            assert answer.json() == {"ok": True}
            assert {response.status_code for response in await asyncio.gather(*blocked)} == {200}

    asyncio.run(asyncio.wait_for(run(), 30))


def test_overview_without_integrations(client, docker):
    docker.add("web", status="paused")
    empty = {"used_percent": None, "total_gb": None, "used_gb": None}
    assert client.get("/api/overview").json() == {
        "services": {"up": 1, "down": 1, "total": 2},
        "cpu_watts": None,
        "memory": empty,
        "disk_data": empty,
    }


def test_overview_while_docker_is_down(client, docker):
    docker.error = api_error(502)
    assert client.get("/api/overview").json()["services"] == {"up": 0, "down": len(REGISTRY), "total": len(REGISTRY)}
