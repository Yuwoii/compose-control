from datetime import UTC, datetime, timedelta

import pytest
import requests
from docker.errors import DockerException
from fakes.docker import FakeDocker, api_error

from compose_control.docker_adapter import DockerAdapter
from compose_control.errors import BackendDenied, BackendUnavailable, ServiceError
from compose_control.registry import ServiceEntry

WEB = ServiceEntry(name="site", kind="docker", ref="web", label="Website", group="apps")
CALLS = {
    "status": lambda adapter: adapter.status(WEB),
    "restart": lambda adapter: adapter.restart(WEB),
    "start": lambda adapter: adapter.start(WEB),
    "stop": lambda adapter: adapter.stop(WEB),
    "logs": lambda adapter: adapter.logs(WEB, 10),
}
ACTIONS = ["restart", "start", "stop", "logs"]


@pytest.fixture
def docker():
    fake = FakeDocker()
    fake.add("web", image="nginx:1.29")
    return fake


@pytest.fixture
def adapter(docker):
    return DockerAdapter(lambda: docker)


def started_ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


def test_running_status(docker, adapter):
    docker.add("web", image="nginx:1.29", health="healthy", started=started_ago(hours=2))
    status = adapter.status(WEB)
    assert 7199 <= status.uptime_seconds <= 7260
    assert status.model_dump(exclude={"uptime_seconds"}) == {
        "name": "site",
        "label": "Website",
        "group": "apps",
        "kind": "docker",
        "state": "running",
        "health": "healthy",
        "image": "nginx:1.29",
        "message": None,
    }


@pytest.mark.parametrize("state", ["exited", "restarting", "created", "paused", "removing", "dead"])
def test_other_states_have_no_uptime(docker, adapter, state):
    docker.add("web", status=state)
    status = adapter.status(WEB)
    assert (status.state, status.uptime_seconds, status.message) == (state, None, None)


def test_state_docker_may_add_later(docker, adapter):
    docker.add("web", status="hibernating")
    status = adapter.status(WEB)
    assert (status.state, status.message) == ("unknown", "docker: unknown state 'hibernating'")


@pytest.mark.parametrize(
    ("docker_says", "expected"),
    [("healthy", "healthy"), ("unhealthy", "unhealthy"), ("starting", "starting"), (None, "none"), ("new", "none")],
)
def test_health(docker, adapter, docker_says, expected):
    docker.add("web", health=docker_says)
    assert adapter.status(WEB).health == expected


@pytest.mark.parametrize(
    ("started", "expected"),
    [
        ("0001-01-01T00:00:00Z", None),
        ("", None),
        (None, None),
        ("yesterday", None),
        ("2999-01-01T00:00:00Z", 0),  # clocks differ
    ],
)
def test_unusual_start_times(docker, adapter, started, expected):
    docker.add("web", started=started)
    assert adapter.status(WEB).uptime_seconds == expected


def test_start_time_with_offset_and_without_fraction(docker, adapter):
    now = datetime.now(UTC) - timedelta(minutes=5)
    docker.add("web", started=(now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+02:00"))
    assert 299 <= adapter.status(WEB).uptime_seconds <= 360


def test_actions_use_the_name_and_a_stop_timeout(docker, adapter):
    adapter.stop(WEB)
    assert docker.state("web") == "exited"
    adapter.start(WEB)
    assert docker.state("web") == "running"
    adapter.restart(WEB)
    assert docker.calls == [("stop", "web", {"timeout": 15}), ("start", "web", {}), ("restart", "web", {"timeout": 15})]
    assert set(docker.inspected) == {"web"}


def test_logs(docker, adapter):
    docker.output = b"2026-01-02T03:04:05Z caf\xc3\xa9 \xff\n"
    assert adapter.logs(WEB, 7) == "2026-01-02T03:04:05Z café \ufffd\n"
    assert docker.calls == [("logs", "web", {"tail": 7, "timestamps": True})]


def test_missing_container(docker, adapter):
    docker.containers.clear()
    status = adapter.status(WEB)
    assert (status.state, status.message) == ("missing", "container 'web' not found")
    for action in ACTIONS:
        with pytest.raises(ServiceError, match=r"^container 'web' not found$") as caught:
            CALLS[action](adapter)
        assert caught.value.status_code == 409


def test_a_name_that_matches_the_id_of_another_container(docker, adapter):
    docker.containers.clear()
    docker.add("other", id="db" + "0" * 62)
    entry = ServiceEntry(name="db", kind="docker", ref="db")
    assert docker.inspect_container("db")["Name"] == "/other"  # what Docker would act on
    assert adapter.status(entry).state == "missing"
    for call in (adapter.stop, adapter.start, adapter.restart, lambda entry: adapter.logs(entry, 1)):
        with pytest.raises(ServiceError, match="not found"):
            call(entry)
    assert docker.calls == []


def test_container_removed_after_the_check(docker, adapter):
    docker.action_error = api_error(404, "No such container: web")
    with pytest.raises(ServiceError, match=r"^container 'web' not found$"):
        adapter.stop(WEB)


ERRORS = [
    (api_error(403), BackendDenied, "CONTROLLED_CONTAINERS"),
    (api_error(405), BackendDenied, "CONTROLLED_CONTAINERS"),
    (api_error(502), BackendUnavailable, "cannot reach"),
    (api_error(503), BackendUnavailable, "cannot reach"),
    (api_error(504), BackendUnavailable, "cannot reach"),
    (api_error(409, "container is marked for removal"), ServiceError, "container is marked for removal"),
    (api_error(500, "driver failed"), ServiceError, "driver failed"),
    (api_error(500), ServiceError, "HTTP 500"),
    (DockerException("http://secret-host"), BackendUnavailable, "cannot reach"),
    (requests.ConnectionError("http://secret-host"), BackendUnavailable, "cannot reach"),
    (requests.ConnectTimeout("http://secret-host"), BackendUnavailable, "cannot reach"),
]


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize(("error", "expected", "text"), ERRORS)
def test_errors(docker, adapter, call, error, expected, text):
    docker.error = error
    with pytest.raises(ServiceError) as caught:
        CALLS[call](adapter)
    assert type(caught.value) is expected
    assert text in str(caught.value)
    assert "secret-host" not in str(caught.value)


@pytest.mark.parametrize("call", ACTIONS)
@pytest.mark.parametrize(("error", "expected", "text"), ERRORS)
def test_errors_after_the_check(docker, adapter, call, error, expected, text):
    docker.action_error = error
    with pytest.raises(ServiceError) as caught:
        CALLS[call](adapter)
    assert type(caught.value) is expected
    assert text in str(caught.value)


def test_a_long_explanation_is_cut(docker, adapter):
    docker.action_error = api_error(500, "x" * 1000)
    with pytest.raises(ServiceError) as caught:
        adapter.stop(WEB)
    assert str(caught.value) == "docker: web: " + "x" * 300


@pytest.mark.parametrize("action", ["restart", "start", "stop"])
def test_timeout_of_an_action(docker, adapter, action):
    docker.action_error = requests.ReadTimeout("http://secret-host")
    with pytest.raises(BackendUnavailable, match=rf"^docker: no answer in time; the {action} may still complete$"):
        CALLS[action](adapter)


def test_connects_on_first_use_and_retries_until_it_works(docker):
    attempts = []

    def connect():
        attempts.append(1)
        if len(attempts) < 3:
            raise DockerException("daemon is not running")
        return docker

    adapter = DockerAdapter(connect)
    assert attempts == []
    for _ in range(2):
        with pytest.raises(BackendUnavailable):
            adapter.status(WEB)
    assert adapter.status(WEB).state == "running"
    adapter.stop(WEB)
    assert len(attempts) == 3


@pytest.mark.parametrize(
    ("cause", "expected", "text"),
    [
        (api_error(403), BackendDenied, "GET /version"),
        (api_error(502), BackendUnavailable, "cannot reach"),
        (api_error(400, "client version is too new"), ServiceError, "client version is too new"),
        (api_error(404), ServiceError, "HTTP 404"),
        (requests.ConnectionError("x"), BackendUnavailable, "cannot reach"),
    ],
)
def test_error_while_connecting(cause, expected, text):
    """docker-py wraps every error of GET /version in a plain DockerException."""

    def connect():
        raise DockerException("Error while fetching server API version") from cause

    with pytest.raises(ServiceError) as caught:
        DockerAdapter(connect).status(WEB)
    assert type(caught.value) is expected
    assert text in str(caught.value)


def test_wrong_docker_host_is_unavailable(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "nonsense://x")
    with pytest.raises(BackendUnavailable):
        DockerAdapter().status(WEB)
