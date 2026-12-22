import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import yaml
from kubernetes.client import (
    ApiClient,
    AppsV1Api,
    Configuration,
    CoreV1Api,
    V1ContainerStatus,
    V1Deployment,
    V1LabelSelector,
    V1ObjectMeta,
    V1Pod,
)
from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException, load_incluster_config, load_kube_config
from urllib3.exceptions import HTTPError, ReadTimeoutError

from compose_control.errors import BackendDenied, BackendUnavailable, ConfigError, ServiceError
from compose_control.models import Action, ServiceStatus, State
from compose_control.orchestrator import make_status
from compose_control.registry import ServiceEntry

log = logging.getLogger(__name__)

REPLICAS_ANNOTATION = "compose-control/replicas-before-stop"
RESTARTED_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
CONTAINER_ANNOTATION = "kubectl.kubernetes.io/default-container"
TIMEOUT = (3, 10)  # seconds to connect, seconds to answer
ATTEMPTS = 3
MAX_LOG_PODS = 10
MAX_EXPLANATION = 300
FAILED_REASONS = {
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
}
OLDEST = datetime.min.replace(tzinfo=UTC)

Patch = dict[str, Any]


class KubernetesAdapter:
    """Controls Deployments. The replica count of a stopped one is kept in an annotation on it, because
    compose-control has no state of its own."""

    def __init__(
        self, apps: AppsV1Api, core: CoreV1Api, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._apps = apps
        self._core = core
        self._now = now

    @classmethod
    def from_environment(cls) -> "KubernetesAdapter":
        client = ApiClient(_load_configuration())
        return cls(AppsV1Api(client), CoreV1Api(client))

    def status(self, entry: ServiceEntry) -> ServiceStatus:
        deployment = self._read(entry.ref)
        if deployment is None:
            return make_status(entry, "missing", message=_not_found(entry.ref))
        container, image = _main_container(deployment)
        desired = _desired(deployment)
        if desired == 0:
            return make_status(entry, "exited", image=image, message="scaled to 0")

        pods = [pod for pod in self._pods(entry.ref, deployment) if not _meta(pod).deletion_timestamp]
        containers = [status for pod in pods if (status := _container_status(pod, container))]
        ready = (deployment.status and deployment.status.ready_replicas) or 0
        state: State = "running" if ready > 0 else "restarting"
        uptime = self._uptime(containers)
        count = f"{ready}/{desired} ready"
        if reason := _failure(deployment, containers):
            return make_status(
                entry, state, health="unhealthy", uptime_seconds=uptime, image=image, message=f"{count}: {reason}"
            )
        if _rolling(deployment, desired):
            return make_status(entry, state, health="starting", uptime_seconds=uptime, image=image, message=count)
        if ready >= desired:
            return make_status(entry, "running", health="healthy", uptime_seconds=uptime, image=image)
        return make_status(entry, state, health="unhealthy", uptime_seconds=uptime, image=image, message=count)

    def restart(self, entry: ServiceEntry) -> None:
        def patch(deployment: V1Deployment) -> Patch | None:
            if _desired(deployment) == 0:  # docker restart starts a stopped container, too
                return _start_patch(entry.ref, deployment)
            if deployment.spec.paused:
                raise ServiceError(f"deployment '{entry.ref}': rollout is paused")
            annotations = {RESTARTED_ANNOTATION: self._now().isoformat()}
            return {"spec": {"template": {"metadata": {"annotations": annotations}}}}

        self._change(entry.ref, "restart", patch)

    def start(self, entry: ServiceEntry) -> None:
        def patch(deployment: V1Deployment) -> Patch | None:
            return _start_patch(entry.ref, deployment) if _desired(deployment) == 0 else None

        self._change(entry.ref, "start", patch)

    def stop(self, entry: ServiceEntry) -> None:
        def patch(deployment: V1Deployment) -> Patch | None:
            desired = _desired(deployment)
            if desired == 0:  # a second stop must not overwrite the count
                return None
            return _scale_patch(deployment, 0, str(desired))

        self._change(entry.ref, "stop", patch)

    def logs(self, entry: ServiceEntry, tail: int) -> str:
        deployment = self._read(entry.ref)
        if deployment is None:
            raise ServiceError(_not_found(entry.ref))
        container, _ = _main_container(deployment)
        pods = sorted(
            self._pods(entry.ref, deployment), key=lambda pod: _meta(pod).creation_timestamp or OLDEST, reverse=True
        )
        if not pods:
            raise ServiceError(f"no pods for '{entry.ref}'")
        texts = {}
        for pod in pods[:MAX_LOG_PODS]:
            name = _meta(pod).name or ""
            text = self._pod_log(entry.ref, name, container, tail)
            if text is not None:
                texts[name] = text
        if not texts:
            raise ServiceError(f"no logs yet for '{entry.ref}'")
        return next(iter(texts.values())) if len(texts) == 1 else _merge(texts, tail)

    def _change(self, ref: str, action: Action, make_patch: Callable[[V1Deployment], Patch | None]) -> None:
        """Reads the Deployment and sends the patch for it. When it changed in between, reads and decides again."""
        namespace, name = ref.split("/")
        for _ in range(ATTEMPTS):
            deployment = self._read(ref)
            if deployment is None:
                raise ServiceError(_not_found(ref))
            patch = make_patch(deployment)
            if patch is None:
                return
            with _translated(f"patch deployments in '{namespace}'", action):
                try:
                    self._apps.patch_namespaced_deployment(name, namespace, patch, _request_timeout=TIMEOUT)
                    return
                except ApiException as exc:
                    if exc.status == 404:
                        raise ServiceError(_not_found(ref)) from exc
                    if exc.status != 409 or "resourceVersion" not in patch.get("metadata", {}):
                        raise
        raise ServiceError(f"deployment '{ref}' keeps changing, try again")

    def _read(self, ref: str) -> V1Deployment | None:
        namespace, name = ref.split("/")
        with _translated(f"get deployments in '{namespace}'"):
            try:
                return self._apps.read_namespaced_deployment(name, namespace, _request_timeout=TIMEOUT)
            except ApiException as exc:
                if exc.status == 404:
                    return None
                raise

    def _pods(self, ref: str, deployment: V1Deployment) -> list[V1Pod]:
        namespace = ref.split("/")[0]
        with _translated(f"list pods in '{namespace}'"):
            return self._core.list_namespaced_pod(
                namespace, label_selector=_selector(deployment.spec.selector), _request_timeout=TIMEOUT
            ).items

    def _pod_log(self, ref: str, pod: str, container: str, tail: int) -> str | None:
        """None if the container has not started or the pod is gone."""
        namespace = ref.split("/")[0]
        with _translated(f"get pods/log in '{namespace}'"):
            try:
                # By default the client decodes strictly, so one invalid byte would hide the whole log.
                response: Any = self._core.read_namespaced_pod_log(
                    pod,
                    namespace,
                    container=container,
                    tail_lines=tail,
                    timestamps=True,
                    _preload_content=False,
                    _request_timeout=TIMEOUT,
                )
            except ApiException as exc:
                if exc.status in (400, 404):
                    return None
                raise
            try:
                data: bytes = response.data
            finally:
                response.release_conn()
        return data.decode("utf-8", "replace")

    def _uptime(self, containers: Iterable[V1ContainerStatus]) -> int | None:
        """From the latest start: every running replica has been up for at least that long."""
        started = [
            status.state.running.started_at
            for status in containers
            if status.state and status.state.running and status.state.running.started_at
        ]
        return max(0, int((self._now() - max(started)).total_seconds())) if started else None


def _load_configuration() -> Configuration:
    configuration = Configuration()
    path = os.environ.get("KUBECONFIG")
    try:
        if not path and os.environ.get("KUBERNETES_SERVICE_HOST"):
            source = "service account"
            load_incluster_config(client_configuration=configuration)  # type: ignore[no-untyped-call]
        else:
            path = path or "~/.kube/config"
            source = f"kubeconfig {path}"
            load_kube_config(  # type: ignore[no-untyped-call]
                path, client_configuration=configuration, persist_config=False
            )
    except ConfigException as exc:
        raise ConfigError([f"{source}: {' '.join(str(exc).split())}"]) from exc
    except OSError as exc:
        raise ConfigError([f"{source}: cannot be read: {exc.strerror}"]) from exc
    except (yaml.YAMLError, ValueError, TypeError, LookupError, AttributeError) as exc:
        # The client does not check the structure. The text of these errors may quote a credential.
        raise ConfigError([f"{source}: is not valid"]) from exc
    configuration.retries = False  # otherwise urllib3 repeats each timeout
    return configuration


@contextmanager
def _translated(call: str, action: Action | None = None) -> Iterator[None]:
    """Turns the client's exceptions into ServiceError. Their own texts contain headers and URLs, so they are only
    logged."""
    try:
        yield
    except ApiException as exc:
        explanation = _explanation(exc)
        log.warning("kubernetes: %s: HTTP %s: %s", call, exc.status, explanation or exc.reason)
        if exc.status in (401, 403):
            raise BackendDenied(f"kubernetes: not allowed to {call}") from exc
        if exc.status == 504 and action:
            raise _timed_out(action) from exc
        # The client reports TLS errors and answers that are not from Kubernetes with status 0.
        if not exc.status or exc.status == 429 or exc.status >= 500:
            raise BackendUnavailable("kubernetes: cannot reach the API") from exc
        raise ServiceError(f"kubernetes: {explanation or f'HTTP {exc.status}'}") from exc
    except HTTPError as exc:
        log.warning("kubernetes: %s: %s", call, exc)
        if action and isinstance(exc, ReadTimeoutError):
            raise _timed_out(action) from exc
        raise BackendUnavailable("kubernetes: cannot reach the API") from exc
    except ValueError as exc:  # pydantic's ValidationError is one
        log.warning("kubernetes: %s: unexpected answer: %s", call, exc)
        raise ServiceError("kubernetes: unexpected answer") from exc


def _timed_out(action: Action) -> BackendUnavailable:
    return BackendUnavailable(f"kubernetes: no answer in time; the {action} may still complete")


def _explanation(exc: ApiException) -> str:
    try:
        return str(json.loads(exc.body or "")["message"])[:MAX_EXPLANATION]
    except (ValueError, TypeError, LookupError):
        return ""


def _not_found(ref: str) -> str:
    return f"deployment '{ref}' not found"


def _meta(item: V1Deployment | V1Pod) -> V1ObjectMeta:
    """Optional in the client's types only: the API server always sends it."""
    return item.metadata or V1ObjectMeta()


def _desired(deployment: V1Deployment) -> int:
    replicas = deployment.spec.replicas
    return 1 if replicas is None else replicas


def _main_container(deployment: V1Deployment) -> tuple[str, str | None]:
    """Name and image."""
    template = deployment.spec.template
    containers = template.spec.containers if template.spec else []
    default = ((template.metadata and template.metadata.annotations) or {}).get(CONTAINER_ANNOTATION)
    main = next((container for container in containers if container.name == default), containers[0])
    return main.name, main.image


def _container_status(pod: V1Pod, container: str) -> V1ContainerStatus | None:
    statuses = (pod.status and pod.status.container_statuses) or []
    return next((status for status in statuses if status.name == container), None)


def _failure(deployment: V1Deployment, containers: Iterable[V1ContainerStatus]) -> str | None:
    for status in containers:
        reason = status.state and status.state.waiting and status.state.waiting.reason
        if reason in FAILED_REASONS:
            return str(reason)
    for condition in (deployment.status and deployment.status.conditions) or []:
        if condition.type == "Progressing" and condition.status == "False":
            return condition.reason or "not progressing"
    return None


def _rolling(deployment: V1Deployment, desired: int) -> bool:
    status = deployment.status
    if status is None or (status.observed_generation or 0) < (_meta(deployment).generation or 0):
        return True
    updated = status.updated_replicas or 0
    return updated < desired or (status.replicas or 0) > updated


def _start_patch(ref: str, deployment: V1Deployment) -> Patch:
    stored = (_meta(deployment).annotations or {}).get(REPLICAS_ANNOTATION, "")
    if not re.fullmatch(r"[1-9][0-9]{0,3}", stored):
        log.warning("%s has no usable annotation %s, starting 1 replica", ref, REPLICAS_ANNOTATION)
        stored = "1"
    return _scale_patch(deployment, int(stored), None)


def _scale_patch(deployment: V1Deployment, replicas: int, stored: str | None) -> Patch:
    """With the resourceVersion, the API server refuses it if the Deployment changed. None removes the annotation."""
    metadata = {
        "resourceVersion": _meta(deployment).resource_version,
        "annotations": {REPLICAS_ANNOTATION: stored},
    }
    return {"metadata": metadata, "spec": {"replicas": replicas}}


def _selector(selector: V1LabelSelector) -> str:
    parts = [f"{key}={value}" for key, value in (selector.match_labels or {}).items()]
    for expression in selector.match_expressions or []:
        values = ",".join(expression.values or [])
        match expression.operator:
            case "Exists":
                parts.append(expression.key)
            case "DoesNotExist":
                parts.append(f"!{expression.key}")
            case operator:  # In, NotIn
                parts.append(f"{expression.key} {operator.lower()} ({values})")
    return ",".join(parts)


def _merge(texts: dict[str, str], tail: int) -> str:
    """The last lines of all pods by time, each with its pod's name after the timestamp."""
    lines: list[tuple[datetime, str]] = []
    for pod, text in texts.items():
        time = OLDEST
        for line in text.removesuffix("\n").split("\n") if text else []:
            stamp, _, rest = line.partition(" ")
            parsed = _parse_time(stamp)
            time = parsed or time  # a line without a time stays behind the one before it
            lines.append((time, f"{stamp} [{pod}] {rest}" if parsed else f"[{pod}] {line}"))
    lines.sort(key=lambda item: item[0])
    return "".join(f"{line}\n" for _, line in lines[-tail:])


def _parse_time(text: str) -> datetime | None:
    try:
        time = datetime.fromisoformat(text)
    except ValueError:
        return None
    return time if time.tzinfo else None
