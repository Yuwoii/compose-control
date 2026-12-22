"""The real Kubernetes client against a local HTTP server, and the ways to configure it."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

pytest.importorskip("kubernetes")

from fakes.kubernetes import FakeCluster
from kubernetes.config import incluster_config

from compose_control.errors import BackendUnavailable, ConfigError, ServiceError
from compose_control.k8s_adapter import KubernetesAdapter
from compose_control.registry import ServiceEntry

WEB = ServiceEntry(name="web", kind="k8s", ref="apps/web")
DEPLOYMENT = "/apis/apps/v1/namespaces/apps/deployments/web"
PODS = "/api/v1/namespaces/apps/pods"


class Server(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = []  # (method, path, content type, body)
        self.tokens = set()
        self.answers = {}  # path without query -> (content type, body)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append(
            (self.command, self.path, self.headers.get("Content-Type"), json.loads(body) if body else None)
        )
        self.server.tokens.add(self.headers.get("Authorization"))
        answer = self.server.answers.get(self.path.split("?")[0])
        if answer is None:  # hang up
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header("Content-Type", answer[0])
        self.send_header("Content-Length", str(len(answer[1])))
        self.end_headers()
        self.wfile.write(answer[1])

    do_GET = do_PATCH = answer

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    with Server() as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def kubeconfig(tmp_path, monkeypatch):
    path = tmp_path / "kubeconfig"
    monkeypatch.setenv("KUBECONFIG", str(path))

    def write(url):
        config = {
            "clusters": [{"name": "c", "cluster": {"server": url}}],
            "users": [{"name": "u", "user": {"token": "kube-token"}}],
            "contexts": [{"name": "x", "context": {"cluster": "c", "user": "u"}}],
            "current-context": "x",
        }
        path.write_text(yaml.safe_dump(config))
        return path

    return write


@pytest.fixture
def cluster(server):
    cluster = FakeCluster()
    cluster.add("apps/web", replicas=2)
    cluster.add_pod("web-1")

    def publish():
        deployment = {**cluster.deployments["apps/web"], "fieldOfANewerVersion": 1}
        server.answers[DEPLOYMENT] = ("application/json", json.dumps(deployment).encode())
        server.answers[PODS] = ("application/json", json.dumps({"items": list(cluster.pods.values())}).encode())

    cluster.publish = publish
    publish()
    return cluster


def test_requests(server, kubeconfig, cluster):
    kubeconfig(server.url)
    adapter = KubernetesAdapter.from_environment()
    server.answers[f"{PODS}/web-1/log"] = ("text/plain", b"2026-01-02T03:04:05Z \xff\n")

    assert adapter.status(WEB).health == "healthy"
    assert adapter.logs(WEB, 7) == "2026-01-02T03:04:05Z \ufffd\n"
    assert server.requests == [
        ("GET", DEPLOYMENT, None, None),
        ("GET", f"{PODS}?labelSelector=app%3Dweb", None, None),
        ("GET", DEPLOYMENT, None, None),
        ("GET", f"{PODS}?labelSelector=app%3Dweb", None, None),
        ("GET", f"{PODS}/web-1/log?container=main&tailLines=7&timestamps=true", None, None),
    ]
    assert server.tokens == {"Bearer kube-token"}


def test_patches(server, kubeconfig, cluster):
    kubeconfig(server.url)
    adapter = KubernetesAdapter.from_environment()
    kept = "compose-control/replicas-before-stop"

    def patch_of(action):
        server.requests.clear()
        action(WEB)
        assert [request[:2] for request in server.requests] == [("GET", DEPLOYMENT), ("PATCH", DEPLOYMENT)]
        content_type, body = server.requests[1][2:]
        assert content_type == "application/strategic-merge-patch+json"
        return body

    assert patch_of(adapter.stop) == {
        "metadata": {"resourceVersion": "100", "annotations": {kept: "2"}},
        "spec": {"replicas": 0},
    }
    restart = patch_of(adapter.restart)
    assert list(restart["spec"]["template"]["metadata"]["annotations"]) == ["kubectl.kubernetes.io/restartedAt"]

    cluster.add("apps/web", replicas=0, annotations={kept: "2"})
    cluster.publish()
    assert patch_of(adapter.start) == {
        "metadata": {"resourceVersion": "100", "annotations": {kept: None}},  # null has to arrive: it removes the key
        "spec": {"replicas": 2},
    }


def test_no_answer_is_not_retried(server, kubeconfig):
    kubeconfig(server.url)
    with pytest.raises(BackendUnavailable):
        KubernetesAdapter.from_environment().status(WEB)
    assert len(server.requests) == 1


def test_refused_connection(server, kubeconfig):
    kubeconfig("http://127.0.0.1:1")
    with pytest.raises(BackendUnavailable):
        KubernetesAdapter.from_environment().status(WEB)


def test_tls_error(server, kubeconfig):
    kubeconfig(server.url.replace("http:", "https:"))
    with pytest.raises(BackendUnavailable):
        KubernetesAdapter.from_environment().status(WEB)


@pytest.mark.parametrize(
    ("path", "content_type", "body", "expected"),
    [
        (DEPLOYMENT, "application/json", b"{", ServiceError),
        (DEPLOYMENT, "application/json", b"[]", ServiceError),
        (DEPLOYMENT, "application/json", b"{}", ServiceError),
        (DEPLOYMENT, "text/html", b"<h1>Log in</h1>", ServiceError),
        (DEPLOYMENT, "image/png", b"x", BackendUnavailable),
        (PODS, "application/json", b"{", ServiceError),
        (PODS, "text/html", b"<h1>Log in</h1>", ServiceError),
    ],
)
def test_answers_that_are_not_from_kubernetes(server, kubeconfig, cluster, path, content_type, body, expected):
    kubeconfig(server.url)
    server.answers[path] = (content_type, body)
    with pytest.raises(ServiceError) as caught:
        KubernetesAdapter.from_environment().status(WEB)
    assert type(caught.value) is expected


# Configuration


def test_no_kubeconfig(kubeconfig, tmp_path):
    with pytest.raises(ConfigError) as caught:
        KubernetesAdapter.from_environment()
    assert caught.value.problems == [
        f"kubeconfig {tmp_path}/kubeconfig: Invalid kube-config file. No configuration found."
    ]


@pytest.mark.parametrize(
    "text",
    [
        "users: [secret-token",
        "secret-token",
        "[secret-token]",
        "users: [{name: u, user: {token: secret-token}}]",
        "{clusters: secret-token, current-context: x}",
        "",
    ],
)
def test_broken_kubeconfig(kubeconfig, text):
    kubeconfig("http://x").write_text(text)
    with pytest.raises(ConfigError) as caught:
        KubernetesAdapter.from_environment()
    (problem,) = caught.value.problems
    assert problem.startswith("kubeconfig /")
    assert "secret-token" not in problem
    assert "\n" not in problem


def test_unreadable_kubeconfig(kubeconfig):
    path = kubeconfig("http://x")
    path.unlink()
    path.mkdir()
    with pytest.raises(ConfigError, match="cannot be read"):
        KubernetesAdapter.from_environment()


@pytest.fixture
def service_account(tmp_path, monkeypatch):
    """What Kubernetes puts into a pod."""
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "192.0.2.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    for name, content in (("SERVICE_TOKEN_FILENAME", "pod-token"), ("SERVICE_CERT_FILENAME", "certificate")):
        (tmp_path / name).write_text(content)
        monkeypatch.setattr(incluster_config, name, str(tmp_path / name))
    return tmp_path


def configuration_of(adapter):
    return adapter._apps.api_client.configuration


def test_in_a_pod(service_account, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", "")  # empty counts as not set
    configuration = configuration_of(KubernetesAdapter.from_environment())
    assert configuration.host == "https://192.0.2.1:443"
    assert configuration.get_api_key_with_prefix("BearerToken") == "bearer pod-token"
    assert configuration.ssl_ca_cert == str(service_account / "SERVICE_CERT_FILENAME")
    assert configuration.verify_ssl
    assert configuration.retries is False


def test_in_a_pod_without_a_token(service_account, monkeypatch):
    monkeypatch.delenv("KUBECONFIG", raising=False)
    (service_account / "SERVICE_TOKEN_FILENAME").unlink()
    with pytest.raises(ConfigError) as caught:
        KubernetesAdapter.from_environment()
    assert caught.value.problems == ["service account: Service token file does not exist."]


def test_kubeconfig_wins_in_a_pod(service_account, kubeconfig):
    kubeconfig("https://192.0.2.2:6443")
    assert configuration_of(KubernetesAdapter.from_environment()).host == "https://192.0.2.2:6443"


def test_default_kubeconfig(kubeconfig, tmp_path, monkeypatch):
    (tmp_path / ".kube").mkdir()
    kubeconfig("https://192.0.2.3:6443").rename(tmp_path / ".kube/config")
    monkeypatch.delenv("KUBECONFIG")
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert configuration_of(KubernetesAdapter.from_environment()).host == "https://192.0.2.3:6443"
