"""Runs against the cluster that setup.sh prepared, with KUBECONFIG set to the file it wrote."""

import time

import pytest

pytest.importorskip("kubernetes")

from conftest import AUTH
from fastapi.testclient import TestClient

from compose_control.k8s_adapter import KubernetesAdapter
from compose_control.registry import ServiceEntry

pytestmark = pytest.mark.kind

REGISTRY = (
    ServiceEntry(name="web", kind="k8s", ref="apps/web"),
    ServiceEntry(name="unlisted", kind="k8s", ref="apps/unlisted"),
    ServiceEntry(name="missing", kind="k8s", ref="apps/missing"),
)


@pytest.fixture
def adapter():
    return KubernetesAdapter.from_environment()


@pytest.fixture
def client(make_app, adapter):
    return TestClient(make_app(REGISTRY, {"k8s": adapter}), headers=AUTH)


def wait_for(check, seconds=90):
    deadline = time.monotonic() + seconds
    while not (result := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(1)
    return result


def web(client):
    return client.get("/api/services/web").json()


def is_healthy(client):
    status = web(client)
    return (status["state"], status["health"]) == ("running", "healthy")


def act(client, action, name="web"):
    answer = client.post(f"/api/services/{name}/{action}")
    assert answer.status_code == 200, answer.text


def pods(adapter):
    """Names of the pods that are not being deleted. The service account may list them."""
    items = adapter._core.list_namespaced_pod("apps", label_selector="app=web").items
    return {pod.metadata.name for pod in items if not pod.metadata.deletion_timestamp}


def test_status(client):
    wait_for(lambda: is_healthy(client))
    status = web(client)
    assert status["image"].startswith("busybox:")
    assert status["uptime_seconds"] >= 0
    assert status["message"] is None


def test_logs_of_both_pods(client, adapter):
    wait_for(lambda: is_healthy(client))
    names = pods(adapter)
    assert len(names) == 2

    def both():
        lines = client.get("/api/services/web/logs?tail=20").json()["logs"].splitlines()
        assert len(lines) <= 20
        return all(any(f"[{name}] tick from {name}" in line for line in lines) for name in names)

    wait_for(both)


def test_restart_replaces_the_pods(client, adapter):
    wait_for(lambda: is_healthy(client))
    before = pods(adapter)
    act(client, "restart")
    wait_for(lambda: is_healthy(client) and not before & pods(adapter))
    assert len(pods(adapter)) == 2


def test_stop_stop_start(client, adapter):
    wait_for(lambda: is_healthy(client))
    act(client, "stop")
    act(client, "stop")
    assert (web(client)["state"], web(client)["message"]) == ("exited", "scaled to 0")
    wait_for(lambda: not pods(adapter))
    act(client, "start")
    wait_for(lambda: is_healthy(client) and len(pods(adapter)) == 2)


def test_deployment_that_rbac_does_not_list(client):
    answer = client.post("/api/services/unlisted/stop")
    assert answer.status_code == 502
    assert answer.json() == {"detail": "kubernetes: not allowed to get deployments in 'apps'"}


def test_missing_deployment(client):
    assert client.get("/api/services/missing").json()["state"] == "missing"
    answer = client.post("/api/services/missing/start")
    assert (answer.status_code, answer.json()) == (409, {"detail": "deployment 'apps/missing' not found"})
