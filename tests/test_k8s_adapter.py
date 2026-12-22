from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

pytest.importorskip("kubernetes")

from conftest import AUTH
from fakes.kubernetes import FakeCluster, api_error, to_model
from fastapi.testclient import TestClient
from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import NewConnectionError, ProtocolError, ReadTimeoutError

from compose_control.errors import BackendDenied, BackendUnavailable, ServiceError
from compose_control.k8s_adapter import KubernetesAdapter
from compose_control.registry import ServiceEntry

ROOT = Path(__file__).parent.parent
NOW = datetime(2026, 1, 2, 4, 4, 5, tzinfo=UTC)  # one hour after fakes.kubernetes.STARTED
REF = "apps/web"
WEB = ServiceEntry(name="site", kind="k8s", ref=REF, label="Website", group="web")
KEPT = "compose-control/replicas-before-stop"
RESTARTED = "kubectl.kubernetes.io/restartedAt"
CALLS = {
    "status": lambda adapter: adapter.status(WEB),
    "restart": lambda adapter: adapter.restart(WEB),
    "start": lambda adapter: adapter.start(WEB),
    "stop": lambda adapter: adapter.stop(WEB),
    "logs": lambda adapter: adapter.logs(WEB, 10),
}


@pytest.fixture
def cluster():
    fake = FakeCluster()
    fake.add(REF, replicas=2)
    fake.add_pod("web-1")
    fake.add_pod("web-2")
    return fake


@pytest.fixture
def adapter(cluster):
    return KubernetesAdapter(cluster, cluster, now=lambda: NOW)


def summary(status):
    return status.state, status.health, status.message


# Status


def test_healthy_status(adapter):
    assert adapter.status(WEB).model_dump() == {
        "name": "site",
        "label": "Website",
        "group": "web",
        "kind": "k8s",
        "state": "running",
        "health": "healthy",
        "uptime_seconds": 3600,
        "image": "nginx:1.29",
        "message": None,
    }


def test_missing(cluster, adapter):
    cluster.deployments.clear()
    status = adapter.status(WEB)
    assert summary(status) == ("missing", "none", "deployment 'apps/web' not found")
    assert (status.image, status.uptime_seconds) == (None, None)


def test_scaled_to_zero(cluster, adapter):
    cluster.add(REF, replicas=0)
    status = adapter.status(WEB)
    assert summary(status) == ("exited", "none", "scaled to 0")
    assert (status.image, status.uptime_seconds) == ("nginx:1.29", None)
    assert ("list", "pods", "apps") not in cluster.calls


@pytest.mark.parametrize(
    "reason",
    [
        "CrashLoopBackOff",
        "ImagePullBackOff",
        "ErrImagePull",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
    ],
)
@pytest.mark.parametrize(("ready", "state"), [(1, "running"), (0, "restarting")])
def test_container_that_cannot_start(cluster, adapter, reason, ready, state):
    cluster.add(REF, replicas=2, ready=ready)
    cluster.add_pod("web-2", waiting=reason)
    assert summary(adapter.status(WEB)) == (state, "unhealthy", f"{ready}/2 ready: {reason}")


def test_failure_wins_over_rolling(cluster, adapter):
    cluster.deployments[REF]["status"]["updatedReplicas"] = 1
    cluster.add_pod("web-3", waiting="ImagePullBackOff")
    assert summary(adapter.status(WEB)) == ("running", "unhealthy", "2/2 ready: ImagePullBackOff")


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ({"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}, "unhealthy"),
        ({"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}, "healthy"),
        ({"type": "Available", "status": "False", "reason": "MinimumReplicasUnavailable"}, "healthy"),
    ],
)
def test_conditions(cluster, adapter, condition, expected):
    cluster.deployments[REF]["status"]["conditions"] = [condition]
    status = adapter.status(WEB)
    assert status.health == expected
    assert status.message == ("2/2 ready: ProgressDeadlineExceeded" if expected == "unhealthy" else None)


def test_ordinary_waiting_is_not_a_failure(cluster, adapter):
    cluster.add(REF, replicas=2, ready=1)
    cluster.add_pod("web-2", waiting="ContainerCreating")
    assert summary(adapter.status(WEB)) == ("running", "unhealthy", "1/2 ready")


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["metadata"].update(generation=2),
        lambda d: d["status"].update(updatedReplicas=1),
        lambda d: d["status"].update(replicas=3),
        lambda d: d["status"].update(replicas=1, updatedReplicas=1),
        lambda d: d["status"].pop("updatedReplicas"),
    ],
    ids=["not observed yet", "old pods left to update", "extra old pod", "pods not created yet", "none updated"],
)
@pytest.mark.parametrize(("ready", "state"), [(2, "running"), (0, "restarting")])
def test_rolling(cluster, adapter, change, ready, state):
    change(cluster.add(REF, replicas=2, ready=ready))
    assert summary(adapter.status(WEB)) == (state, "starting", f"{ready}/2 ready")


def test_new_deployment_without_status(cluster, adapter):
    cluster.pods.clear()
    cluster.deployments[REF]["status"] = {}
    status = adapter.status(WEB)
    assert summary(status) == ("restarting", "starting", "0/2 ready")
    assert status.uptime_seconds is None


@pytest.mark.parametrize(("ready", "state"), [(1, "running"), (0, "restarting")])
def test_not_all_ready(cluster, adapter, ready, state):
    cluster.add(REF, replicas=2, ready=ready)
    assert summary(adapter.status(WEB)) == (state, "unhealthy", f"{ready}/2 ready")


def test_absent_replicas_mean_one(cluster, adapter):
    del cluster.add(REF, replicas=1)["spec"]["replicas"]
    assert adapter.status(WEB).state == "running"
    adapter.stop(WEB)
    assert cluster.annotations(REF) == {KEPT: "1"}


def test_uptime_is_that_of_the_newest_main_container(cluster, adapter):
    cluster.add_pod("web-2", started="2026-01-02T04:03:05Z")
    cluster.add_pod("web-3", started="2026-01-02T04:04:00Z", deleted="2026-01-02T04:04:01Z")
    assert adapter.status(WEB).uptime_seconds == 60


def test_terminating_pods_do_not_count_as_failure(cluster, adapter):
    cluster.add_pod("web-3", waiting="CrashLoopBackOff", deleted="2026-01-02T04:04:01Z")
    assert adapter.status(WEB).health == "healthy"


@pytest.mark.parametrize(("annotation", "image"), [("side", "s:1"), ("main", "nginx:1.29"), ("gone", "nginx:1.29")])
def test_main_container(cluster, adapter, annotation, image):
    template = cluster.deployments[REF]["spec"]["template"]
    template["metadata"]["annotations"] = {"kubectl.kubernetes.io/default-container": annotation}
    assert adapter.status(WEB).image == image
    adapter.logs(WEB, 5)
    assert cluster.log_options[0][1]["container"] == ("side" if annotation == "side" else "main")


def test_selector(cluster, adapter):
    cluster.deployments[REF]["spec"]["selector"] = {
        "matchLabels": {"app": "web", "tier": "front"},
        "matchExpressions": [
            {"key": "track", "operator": "In", "values": ["a", "b"]},
            {"key": "zone", "operator": "NotIn", "values": ["x"]},
            {"key": "owner", "operator": "Exists"},
            {"key": "canary", "operator": "DoesNotExist"},
        ],
    }
    adapter.status(WEB)
    assert cluster.selectors == ["app=web,tier=front,track in (a,b),zone notin (x),owner,!canary"]


# Actions


def test_stop_stop_start_keeps_the_count(cluster, adapter):
    cluster.add(REF, replicas=3)
    adapter.stop(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (0, {KEPT: "3"})
    adapter.stop(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (0, {KEPT: "3"})
    adapter.start(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (3, {})
    adapter.start(WEB)
    assert len(cluster.patches) == 2


def test_stop_keeps_other_annotations(cluster, adapter):
    cluster.add(REF, replicas=2, annotations={"team": "blue"})
    adapter.stop(WEB)
    adapter.start(WEB)
    assert cluster.annotations(REF) == {"team": "blue"}


@pytest.mark.parametrize("stored", [None, "", "0", "-1", "03", "2.5", "many", "10000", "3\n", "٣"])
def test_start_without_a_usable_count(cluster, adapter, stored, caplog):
    cluster.add(REF, replicas=0, annotations={} if stored is None else {KEPT: stored})
    adapter.start(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (1, {})
    assert "starting 1 replica" in caplog.text


def test_restart_changes_only_the_template(cluster, adapter):
    adapter.restart(WEB)
    patch = {"spec": {"template": {"metadata": {"annotations": {RESTARTED: "2026-01-02T04:04:05+00:00"}}}}}
    assert cluster.patches == [patch]
    assert cluster.replicas(REF) == 2
    assert cluster.deployments[REF]["spec"]["template"]["metadata"]["labels"] == {"app": "web"}


def test_two_restarts_within_a_second_are_two_changes(cluster):
    times = iter([NOW, NOW + timedelta(milliseconds=300)])
    adapter = KubernetesAdapter(cluster, cluster, now=lambda: next(times))
    adapter.restart(WEB)
    adapter.restart(WEB)
    assert cluster.deployments[REF]["metadata"]["generation"] == 3


def test_restart_while_stopped_starts(cluster, adapter):
    cluster.add(REF, replicas=0, annotations={KEPT: "4"})
    adapter.restart(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (4, {})
    assert "annotations" not in cluster.deployments[REF]["spec"]["template"]["metadata"]


def test_restart_while_paused(cluster, adapter):
    cluster.deployments[REF]["spec"]["paused"] = True
    with pytest.raises(ServiceError, match="rollout is paused") as caught:
        adapter.restart(WEB)
    assert caught.value.status_code == 409
    assert cluster.patches == []


def test_restart_ignores_a_concurrent_status_change(cluster, adapter):
    cluster.before_patch = [lambda: cluster.touch(REF)]
    adapter.restart(WEB)
    assert len(cluster.patches) == 1


def test_scaled_by_somebody_else_during_stop(cluster, adapter):
    cluster.before_patch = [lambda: cluster.scale(REF, 5)]
    adapter.stop(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (0, {KEPT: "5"})


def test_stopped_by_somebody_else_during_stop(cluster, adapter):
    """Reading again is not enough: without a new decision, 0 would be stored as the count."""

    def other_stop():
        cluster.annotations(REF)[KEPT] = "2"
        cluster.scale(REF, 0)

    cluster.before_patch = [other_stop]
    adapter.stop(WEB)
    assert (cluster.replicas(REF), cluster.annotations(REF)) == (0, {KEPT: "2"})


def test_started_by_somebody_else_during_start(cluster, adapter):
    cluster.add(REF, replicas=0, annotations={KEPT: "2"})
    cluster.before_patch = [lambda: cluster.scale(REF, 7)]
    adapter.start(WEB)
    assert cluster.replicas(REF) == 7


@pytest.mark.parametrize(("conflicts", "works"), [(2, True), (3, False)])
def test_conflicts(cluster, adapter, conflicts, works):
    cluster.before_patch = [lambda: cluster.touch(REF)] * conflicts
    if works:
        adapter.stop(WEB)
        assert cluster.replicas(REF) == 0
    else:
        with pytest.raises(ServiceError, match=r"^deployment 'apps/web' keeps changing, try again$") as caught:
            adapter.stop(WEB)
        assert caught.value.status_code == 409
        assert cluster.replicas(REF) == 2
    assert len(cluster.patches) == 3


def test_conflict_during_restart_is_not_repeated(cluster, adapter):
    cluster.errors[("patch", "deployments")] = api_error(409, "being deleted")
    with pytest.raises(ServiceError, match="being deleted"):
        adapter.restart(WEB)
    assert cluster.calls.count(("patch", "deployments", "apps")) == 1


# Logs


def test_logs_of_one_pod_are_unchanged(cluster, adapter):
    del cluster.pods["web-2"]
    cluster.output["web-1"] = b"2026-01-02T03:04:05Z caf\xc3\xa9 \xff\r\nno time\n\n"
    assert adapter.logs(WEB, 7) == "2026-01-02T03:04:05Z café \ufffd\r\nno time\n\n"
    assert cluster.log_options == [("web-1", {"container": "main", "tail_lines": 7, "timestamps": True})]
    assert cluster.released == 1


def test_logs_of_several_pods_are_merged(cluster, adapter):
    # As text, "05.1Z" would sort behind "05.12Z", and the time with an offset last.
    cluster.output["web-1"] = b"2026-01-02T03:04:05.1Z a1\nTraceback\r and more\n2026-01-02T05:04:07+02:00 a2\n"
    cluster.output["web-2"] = b"2026-01-02T03:04:05.120000001Z b1\n2026-01-02T03:04:06Z\n2026-01-02T03:04:08Z b3"
    lines = [
        "2026-01-02T03:04:05.1Z [web-1] a1",
        "[web-1] Traceback\r and more",
        "2026-01-02T03:04:05.120000001Z [web-2] b1",
        "2026-01-02T03:04:06Z [web-2] ",
        "2026-01-02T05:04:07+02:00 [web-1] a2",
        "2026-01-02T03:04:08Z [web-2] b3",
    ]
    assert adapter.logs(WEB, 100) == "\n".join(lines) + "\n"
    assert adapter.logs(WEB, 2) == "\n".join(lines[-2:]) + "\n"


def test_a_line_that_starts_with_a_date_without_time_zone(cluster, adapter):
    cluster.output["web-1"] = b"2026-01-02 nonsense\n"
    assert adapter.logs(WEB, 10).splitlines()[0] == "[web-1] 2026-01-02 nonsense"


def test_logs_when_no_pod_has_written_anything(cluster, adapter):
    cluster.output = {"web-1": b"", "web-2": b""}
    assert adapter.logs(WEB, 10) == ""


def test_logs_of_the_ten_newest_pods(cluster, adapter):
    cluster.pods.clear()
    for number in range(12):
        cluster.add_pod(f"web-{number}", created=f"2026-01-02T03:{number:02}:00Z")
    adapter.logs(WEB, 10)
    assert [pod for pod, _ in cluster.log_options] == [f"web-{number}" for number in range(11, 1, -1)]


def test_logs_of_a_terminating_pod(cluster, adapter):
    cluster.pods.clear()
    cluster.add_pod("web-9", deleted="2026-01-02T04:04:01Z")
    assert "hello from web-9" in adapter.logs(WEB, 10)


@pytest.mark.parametrize("status", [400, 404])
def test_logs_skip_pods_without_a_log(cluster, adapter, status):
    cluster.output["web-2"] = api_error(status, "container is waiting to start")
    assert adapter.logs(WEB, 10) == "2026-01-02T03:04:05Z hello from web-1\n"
    cluster.output["web-1"] = api_error(status)
    with pytest.raises(ServiceError, match=r"^no logs yet for 'apps/web'$"):
        adapter.logs(WEB, 10)


def test_logs_with_another_error(cluster, adapter):
    cluster.output["web-2"] = api_error(403)
    with pytest.raises(BackendDenied, match=r"^kubernetes: not allowed to get pods/log in 'apps'$"):
        adapter.logs(WEB, 10)


def test_logs_without_pods(cluster, adapter):
    cluster.pods.clear()
    with pytest.raises(ServiceError, match=r"^no pods for 'apps/web'$"):
        adapter.logs(WEB, 10)


# Errors


def unexpected_answer():
    try:
        to_model({"spec": {"replicas": "many"}}, "V1Deployment")
    except ValueError as exc:
        return exc


ERRORS = [
    (api_error(401, "secret-host"), BackendDenied, "kubernetes: not allowed to {call} in 'apps'"),
    (api_error(403, "secret-host"), BackendDenied, "kubernetes: not allowed to {call} in 'apps'"),
    (api_error(429), BackendUnavailable, "kubernetes: cannot reach the API"),
    (api_error(500, "secret-host"), BackendUnavailable, "kubernetes: cannot reach the API"),
    (api_error(503), BackendUnavailable, "kubernetes: cannot reach the API"),
    (ApiException(status=0, reason="SSLError secret-host"), BackendUnavailable, "kubernetes: cannot reach the API"),
    (NewConnectionError(None, "secret-host"), BackendUnavailable, "kubernetes: cannot reach the API"),
    (ProtocolError("secret-host"), BackendUnavailable, "kubernetes: cannot reach the API"),
    (api_error(422, "spec is invalid"), ServiceError, "kubernetes: spec is invalid"),
    (api_error(422, "x" * 1000), ServiceError, "kubernetes: " + "x" * 300),
    (api_error(422), ServiceError, "kubernetes: HTTP 422"),
    (unexpected_answer(), ServiceError, "kubernetes: unexpected answer"),
]


@pytest.mark.parametrize(
    ("call", "verb", "resource"),
    [
        ("status", "get", "deployments"),
        ("status", "list", "pods"),
        ("restart", "get", "deployments"),
        ("restart", "patch", "deployments"),
        ("start", "get", "deployments"),
        ("start", "patch", "deployments"),
        ("stop", "get", "deployments"),
        ("stop", "patch", "deployments"),
        ("logs", "get", "deployments"),
        ("logs", "list", "pods"),
        ("logs", "get", "pods/log"),
    ],
)
@pytest.mark.parametrize(("error", "expected", "text"), ERRORS)
def test_errors(cluster, adapter, call, verb, resource, error, expected, text):
    if call == "start":
        cluster.add(REF, replicas=0)
    cluster.errors[(verb, resource)] = error
    with pytest.raises(ServiceError) as caught:
        CALLS[call](adapter)
    assert type(caught.value) is expected
    assert str(caught.value) == text.format(call=f"{verb} {resource}")


@pytest.mark.parametrize("action", ["restart", "start", "stop"])
@pytest.mark.parametrize("error", [ReadTimeoutError(None, "/secret", "timed out"), api_error(504)])
def test_timeout_of_an_action(cluster, adapter, action, error):
    if action == "start":
        cluster.add(REF, replicas=0)
    cluster.errors[("patch", "deployments")] = error
    with pytest.raises(BackendUnavailable, match=rf"^kubernetes: no answer in time; the {action} may still complete$"):
        CALLS[action](adapter)
    cluster.errors = {("get", "deployments"): error}
    with pytest.raises(BackendUnavailable, match=r"^kubernetes: cannot reach the API$"):
        CALLS[action](adapter)


@pytest.mark.parametrize("call", ["restart", "start", "stop", "logs"])
def test_missing_deployment(cluster, adapter, call):
    cluster.deployments.clear()
    with pytest.raises(ServiceError, match=r"^deployment 'apps/web' not found$") as caught:
        CALLS[call](adapter)
    assert caught.value.status_code == 409


def test_deployment_deleted_during_an_action(cluster, adapter):
    cluster.before_patch = [cluster.deployments.clear]
    with pytest.raises(ServiceError, match=r"^deployment 'apps/web' not found$"):
        adapter.stop(WEB)


# Together with the rest


def test_through_the_api(cluster, adapter, make_app):
    """A refused namespace marks only its own entry; both kinds share the same routes."""
    cluster.add("apps/api")
    registry = (
        ServiceEntry(name="hidden", kind="k8s", ref="other/x"),
        ServiceEntry(name="api", kind="k8s", ref="apps/api"),
    )
    read = cluster.read_namespaced_deployment

    def refuse_other(name, namespace, **options):
        if namespace == "other":
            raise api_error(403)
        return read(name, namespace, **options)

    cluster.read_namespaced_deployment = refuse_other
    client = TestClient(make_app(registry, {"k8s": adapter}), headers=AUTH)
    services = client.get("/api/services").json()["services"]
    assert [(service["state"], service["message"]) for service in services] == [
        ("unknown", "kubernetes: not allowed to get deployments in 'other'"),
        ("running", None),
    ]
    assert client.post("/api/services/api/stop").json() == {"ok": True, "service": "api", "action": "stop"}
    assert cluster.replicas("apps/api") == 0
    answer = client.post("/api/services/hidden/stop")
    assert (answer.status_code, answer.json()["detail"]) == (
        502,
        "kubernetes: not allowed to get deployments in 'other'",
    )


def test_rbac_allows_exactly_the_calls(cluster, adapter):
    for call in CALLS.values():
        call(adapter)
    used = {(resource, verb) for verb, resource, _ in cluster.calls}

    documents = {item["kind"]: item for item in yaml.safe_load_all((ROOT / "deploy/kubernetes/rbac.yaml").read_text())}
    role, binding, account = (documents[kind] for kind in ("Role", "RoleBinding", "ServiceAccount"))
    allowed = {(resource, verb) for rule in role["rules"] for resource in rule["resources"] for verb in rule["verbs"]}
    assert allowed == used
    assert {tuple(rule["resources"]): rule["apiGroups"] for rule in role["rules"]} == {
        ("deployments",): ["apps"],
        ("pods",): [""],
        ("pods/log",): [""],
    }
    assert role["rules"][0]["resourceNames"] == ["web"]
    assert role["metadata"]["namespace"] == binding["metadata"]["namespace"] == "apps"
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": role["metadata"]["name"],
    }
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": account["metadata"]["name"], "namespace": account["metadata"]["namespace"]}
    ]


def test_default_clock(cluster):
    started = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cluster.pods.clear()
    cluster.add_pod("web-1", started=started)
    assert 299 <= KubernetesAdapter(cluster, cluster).status(WEB).uptime_seconds <= 360
