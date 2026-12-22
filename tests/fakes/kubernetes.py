"""An in-memory stand-in for AppsV1Api and CoreV1Api, with the parts KubernetesAdapter uses.

Objects are kept as the JSON the API server would send and go through the real client's models.
"""

import json
from copy import deepcopy
from types import SimpleNamespace

from kubernetes.client import ApiClient, Configuration
from kubernetes.client.exceptions import ApiException

STARTED = "2026-01-02T03:04:05Z"
_client = ApiClient(Configuration())


def to_model(value, name):
    return _client.deserialize(json.dumps(value), name, "application/json")


def api_error(status, message=""):
    """The exception the client raises for an HTTP answer. An empty message is an answer without a body."""
    body = json.dumps({"kind": "Status", "message": message, "code": status}) if message else ""
    response = SimpleNamespace(status=status, reason="Reason", data=body.encode(), headers={"X-From": "secret-host"})
    try:
        ApiException.from_response(http_resp=response, body=body, data=None)
    except ApiException as exc:
        return exc


def merge(target, patch):
    """A strategic merge patch as far as it is needed here: null removes a key."""
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            merge(target.setdefault(key, {}), value)
        else:
            target[key] = value


class FakeCluster:
    def __init__(self):
        self.deployments = {}
        self.pods = {}
        self.output = {}  # pod name -> bytes, or an exception to raise
        self.calls = []  # (verb, resource, namespace)
        self.patches = []
        self.log_options = []
        self.released = 0  # connections of log requests given back to the pool
        self.selectors = []
        self.errors = {}  # (verb, resource) -> exception
        self.before_patch = []  # each one is called once: a change by somebody else

    def add(self, ref, replicas=1, ready=None, annotations=None):
        """A Deployment that has finished rolling out, without pods."""
        namespace, name = ref.split("/")
        ready = replicas if ready is None else ready
        self.deployments[ref] = {
            "metadata": {
                "name": name,
                "namespace": namespace,
                "generation": 1,
                "resourceVersion": "100",
                "annotations": annotations or {},
            },
            "spec": {
                "replicas": replicas,
                "selector": {"matchLabels": {"app": name}},
                "template": {
                    "metadata": {"labels": {"app": name}},
                    "spec": {"containers": [{"name": "main", "image": "nginx:1.29"}, {"name": "side", "image": "s:1"}]},
                },
            },
            "status": {
                "observedGeneration": 1,
                "replicas": replicas,
                "updatedReplicas": replicas,
                "readyReplicas": ready,
            },
        }
        return self.deployments[ref]

    def add_pod(self, name, *, started=STARTED, waiting=None, created=STARTED, deleted=None, container="main"):
        state = {"waiting": {"reason": waiting}} if waiting else {"running": {"startedAt": started}}
        self.pods[name] = {
            "metadata": {"name": name, "namespace": "apps", "creationTimestamp": created},
            "status": {
                "containerStatuses": [
                    {"name": "side", "image": "s:1", "imageID": "", "ready": True, "restartCount": 0,
                     "state": {"running": {"startedAt": "2026-01-02T09:00:00Z"}}},
                    {"name": container, "image": "nginx:1.29", "imageID": "", "ready": not waiting, "restartCount": 0,
                     "state": state},
                ]
            },
        }  # fmt: skip
        if deleted:
            self.pods[name]["metadata"]["deletionTimestamp"] = deleted
        self.output[name] = f"{started} hello from {name}\n".encode()

    def touch(self, ref):
        """What every write does, also one that only changes the status."""
        metadata = self.deployments[ref]["metadata"]
        metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)

    def scale(self, ref, replicas):
        self.deployments[ref]["spec"]["replicas"] = replicas
        self.touch(ref)

    def replicas(self, ref):
        return self.deployments[ref]["spec"]["replicas"]

    def annotations(self, ref):
        return self.deployments[ref]["metadata"]["annotations"]

    def read_namespaced_deployment(self, name, namespace, *, _request_timeout):
        self._call("get", "deployments", namespace, _request_timeout)
        return to_model(self._find(namespace, name), "V1Deployment")

    def patch_namespaced_deployment(self, name, namespace, body, *, _request_timeout):
        if self.before_patch:
            self.before_patch.pop(0)()
        self._call("patch", "deployments", namespace, _request_timeout)
        deployment = self._find(namespace, name)
        self.patches.append(deepcopy(body))
        body = deepcopy(body)
        version = body.get("metadata", {}).pop("resourceVersion", None)
        if version not in (None, deployment["metadata"]["resourceVersion"]):
            raise api_error(409, "the object has been modified")
        spec = deepcopy(deployment["spec"])
        merge(deployment, body)
        if deployment["spec"] != spec:
            deployment["metadata"]["generation"] += 1
        self.touch(f"{namespace}/{name}")
        return to_model(deployment, "V1Deployment")

    def list_namespaced_pod(self, namespace, *, label_selector, _request_timeout):
        self._call("list", "pods", namespace, _request_timeout)
        self.selectors.append(label_selector)
        return to_model({"items": list(self.pods.values())}, "V1PodList")

    def read_namespaced_pod_log(self, name, namespace, *, _preload_content, _request_timeout, **options):
        self._call("get", "pods/log", namespace, _request_timeout)
        assert _preload_content is False
        self.log_options.append((name, options))
        output = self.output[name]
        if isinstance(output, Exception):
            raise output
        return SimpleNamespace(data=output, release_conn=self._release)

    def _release(self):
        self.released += 1

    def _call(self, verb, resource, namespace, timeout):
        assert timeout == (3, 10)
        self.calls.append((verb, resource, namespace))
        if error := self.errors.get((verb, resource)):
            raise error

    def _find(self, namespace, name):
        if f"{namespace}/{name}" not in self.deployments:
            raise api_error(404, f'deployments.apps "{name}" not found')
        return self.deployments[f"{namespace}/{name}"]
