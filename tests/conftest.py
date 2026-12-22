import pytest
from fakes.docker import FakeDocker
from fastapi.testclient import TestClient

from compose_control.api import create_app
from compose_control.docker_adapter import DockerAdapter
from compose_control.orchestrator import ServiceManager
from compose_control.registry import ServiceEntry

TOKEN = "test-token-0123456789-0123456789-abc"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
REGISTRY = (
    ServiceEntry(name="web", kind="docker", ref="web", label="Website", group="apps"),
    ServiceEntry(name="database", kind="docker", ref="web-db"),
)


@pytest.fixture
def docker():
    fake = FakeDocker()
    fake.add("web", image="nginx:1.29")
    fake.add("web-db", image="postgres:18")
    return fake


@pytest.fixture
def make_app(docker):
    def make(registry=REGISTRY, adapters=None, **integrations):
        adapters = adapters or {"docker": DockerAdapter(lambda: docker)}
        return create_app(token=TOKEN, services=ServiceManager(registry, adapters), **integrations)

    return make


@pytest.fixture
def client(make_app):
    return TestClient(make_app(), headers=AUTH)
