"""Real docker-py against a fake daemon: is every request it makes allowed by the socket proxy in the example?"""

import http.server
import json
import re
import socketserver
import threading
from pathlib import Path

import docker
import pytest
import yaml

from compose_control.docker_adapter import DockerAdapter
from compose_control.errors import BackendDenied, BackendUnavailable, ServiceError
from compose_control.registry import ServiceEntry

ROOT = Path(__file__).parent.parent
WEB = ServiceEntry(name="site", kind="docker", ref="web")
LOG_LINE = b"2026-01-02T03:04:05.000000000Z hello\n"


class Daemon(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.requests = []  # (method, path with query)
        self.refuse = {}  # part of a path -> status
        super().__init__(str(path), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def _handle(self):
        self.server.requests.append((self.command, self.path))
        path = self.path.partition("?")[0]
        for part, status in self.server.refuse.items():
            if part in path:
                return self._send(status, b"")
        if path == "/version":
            return self._send(200, json.dumps({"ApiVersion": "1.51"}).encode())
        if path.endswith("/json"):
            state = {"Status": "running", "StartedAt": "2026-01-02T03:04:05.123456789Z"}
            container = {"Name": "/web", "State": state, "Config": {"Image": "nginx:1.29", "Tty": False}}
            return self._send(200, json.dumps(container).encode())
        if path.endswith("/logs"):  # the frame format of a container without a TTY: stream, 3 zero bytes, length
            return self._send(200, b"\x01\0\0\0" + len(LOG_LINE).to_bytes(4, "big") + LOG_LINE)
        return self._send(304 if path.endswith("/start") else 204, b"")

    do_GET = do_POST = _handle

    def _send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def address_string(self):
        return "unix"

    def log_message(self, *args):
        pass


@pytest.fixture
def daemon(tmp_path):
    with Daemon(tmp_path / "d.sock") as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def adapter(daemon):
    return DockerAdapter(lambda: docker.DockerClient(base_url=f"unix://{daemon.server_address}", timeout=5).api)


@pytest.fixture(scope="module")
def allowed():
    """The rules of the example, applied as the proxy does: whole path, without the query."""
    options = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["socket-proxy"]["command"]
    rules = {}
    for option in options:
        if match := re.fullmatch(r"-allow(GET|POST)=(.*)", option):
            rules[match[1]] = re.sub(r"\$\{CONTROLLED_CONTAINERS[^}]*\}", "web|web-db", match[2])
    assert set(rules) == {"GET", "POST"}
    return lambda method, path: bool(re.search(f"^{rules[method]}$", path.partition("?")[0]))


def test_every_request_passes_the_proxy_rules(daemon, adapter, allowed):
    assert adapter.status(WEB).image == "nginx:1.29"
    adapter.restart(WEB)
    adapter.stop(WEB)
    adapter.start(WEB)
    assert adapter.logs(WEB, 5) == LOG_LINE.decode()

    assert [request for request in daemon.requests if not allowed(*request)] == []
    prefix = "/v1.51/containers/web"
    made = [(method, path.replace(prefix, "")) for method, path in daemon.requests]
    inspect = ("GET", "/json")
    assert made[:8] == [
        ("GET", "/version"),
        inspect,
        inspect,
        ("POST", "/restart?t=15"),
        inspect,
        ("POST", "/stop?t=15"),
        inspect,
        ("POST", "/start"),
    ]
    assert made[8] == inspect
    assert made[9][1].startswith("/logs?") and "tail=5" in made[9][1] and "timestamps=1" in made[9][1]
    assert made[10:] == [inspect]


def test_the_default_client(daemon, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", f"unix://{daemon.server_address}")
    adapter = DockerAdapter()
    assert adapter.status(WEB).state == "running"
    assert adapter._client().timeout == 10


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1.51/containers/json"),
        ("GET", "/v1.51/containers/web/archive"),
        ("GET", "/v1.51/containers/other/json"),
        ("GET", "/v1.51/containers/web-db2/json"),
        ("GET", "/v1.51/containers/web/json/x"),
        ("GET", "/version/../v1.51/info"),
        ("POST", "/v1.51/containers/web/exec"),
        ("POST", "/v1.51/containers/web/kill"),
        ("POST", "/v1.51/containers/other/stop"),
        ("POST", "/v1.51/containers/create"),
    ],
)
def test_the_proxy_rules_refuse_everything_else(allowed, method, path):
    assert not allowed(method, path)


def test_a_proxy_that_refuses(daemon, adapter):
    daemon.refuse = {"/version": 403}
    with pytest.raises(BackendDenied, match="GET /version"):
        adapter.status(WEB)
    daemon.refuse = {"/json": 403}
    with pytest.raises(BackendDenied, match="access to 'web'"):
        adapter.status(WEB)
    daemon.refuse = {"/stop": 405}
    with pytest.raises(BackendDenied):
        adapter.stop(WEB)
    daemon.refuse = {"/": 502}  # the proxy runs, the daemon does not
    with pytest.raises(BackendUnavailable):
        adapter.status(WEB)
    daemon.refuse = {"/stop": 500}
    with pytest.raises(ServiceError, match="HTTP 500"):
        adapter.stop(WEB)


def test_no_daemon(tmp_path):
    adapter = DockerAdapter(lambda: docker.DockerClient(base_url=f"unix://{tmp_path}/none.sock").api)
    with pytest.raises(BackendUnavailable):
        adapter.status(WEB)
