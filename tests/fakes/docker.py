"""An in-memory stand-in for docker.APIClient, with the parts DockerAdapter uses."""

import requests
from docker.errors import create_api_error_from_http_exception

STARTED = "2026-01-02T03:04:05.123456789Z"


def api_error(status, message=""):
    """The exception docker-py raises for an HTTP answer. An empty message is an answer without a body."""
    response = requests.Response()
    response.status_code = status
    response.url = "http://secret-host:2375/v1.51/containers/web/json"
    response.reason = "Reason"
    response._content = b'{"message": "%s"}' % message.encode() if message else b""
    try:
        create_api_error_from_http_exception(requests.HTTPError(response=response))
    except requests.HTTPError as exc:
        return exc


class FakeDocker:
    def __init__(self):
        self.containers = {}
        self.calls = []  # (method, ref, options), without the inspect calls
        self.inspected = []
        self.error = None  # raised by every method
        self.action_error = None  # raised by everything except inspect_container
        self.output = b"2026-01-02T03:04:05.000000000Z hello\n"

    def add(self, name, *, id=None, image="example:1", status="running", health=None, started=STARTED):
        state = {"Status": status, "StartedAt": started}
        if health:
            state["Health"] = {"Status": health}
        self.containers[name] = {
            "Id": id or f"{len(self.containers):064x}",
            "Name": f"/{name}",
            "State": state,
            "Config": {"Image": image, "Env": ["PASSWORD=container-secret"]},
        }

    def state(self, name):
        return self.containers[name]["State"]["Status"]

    def inspect_container(self, ref):
        self.inspected.append(ref)
        if self.error:
            raise self.error
        return self._find(ref)

    def start(self, ref):
        self._act("start", ref, "running")

    def stop(self, ref, timeout=None):
        self._act("stop", ref, "exited", timeout=timeout)

    def restart(self, ref, timeout=10):
        self._act("restart", ref, "running", timeout=timeout)

    def logs(self, ref, tail="all", timestamps=False):
        self._act("logs", ref, None, tail=tail, timestamps=timestamps)
        return self.output

    def _act(self, method, ref, new_status, **options):
        self.calls.append((method, ref, options))
        if self.error or self.action_error:
            raise self.error or self.action_error
        container = self._find(ref)
        if new_status:
            container["State"]["Status"] = new_status

    def _find(self, ref):
        """Like Docker: the exact name first, then the start of an ID."""
        if ref in self.containers:
            return self.containers[ref]
        for container in self.containers.values():
            if container["Id"].startswith(ref):
                return container
        raise api_error(404, f"No such container: {ref}")
