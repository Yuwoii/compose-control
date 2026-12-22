import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, get_args

import docker
import requests
from docker.errors import APIError, DockerException, NotFound

from compose_control.errors import BackendDenied, BackendUnavailable, ServiceError
from compose_control.models import Action, Health, ServiceStatus, State
from compose_control.orchestrator import make_status
from compose_control.registry import ServiceEntry

log = logging.getLogger(__name__)

STOP_SECONDS = 15  # before Docker kills the container
MAX_EXPLANATION = 300


def _connect() -> docker.APIClient:
    return docker.from_env(timeout=10).api


class DockerAdapter:
    """Uses the low-level client with the registry's ref in every call.

    The high-level Container object switches to the 64-digit ID after the first call, and a socket proxy cannot match
    that against an allowlist of names.
    """

    def __init__(self, client_factory: Callable[[], docker.APIClient] | None = None) -> None:
        self._connect = client_factory or _connect
        self._cached_client: docker.APIClient | None = None
        self._lock = threading.Lock()

    def status(self, entry: ServiceEntry) -> ServiceStatus:
        container = self._inspect(entry.ref)
        if container is None:
            return make_status(entry, "missing", message=_not_found(entry.ref))
        raw: Any = container.get("State") or {}
        state: State = raw.get("Status")
        message = None
        if state not in get_args(State):
            state, message = "unknown", f"docker: unknown state {state!r}"
        health: Health = raw["Health"].get("Status") if raw.get("Health") else "none"
        if health not in get_args(Health):
            health = "none"
        return make_status(
            entry,
            state,
            health=health,
            uptime_seconds=_seconds_since(raw.get("StartedAt")) if state == "running" else None,
            image=(container.get("Config") or {}).get("Image"),
            message=message,
        )

    def restart(self, entry: ServiceEntry) -> None:
        self._act(entry.ref, "restart", timeout=STOP_SECONDS)

    def start(self, entry: ServiceEntry) -> None:
        self._act(entry.ref, "start")

    def stop(self, entry: ServiceEntry) -> None:
        self._act(entry.ref, "stop", timeout=STOP_SECONDS)

    def logs(self, entry: ServiceEntry, tail: int) -> str:
        self._require(entry.ref)
        try:
            output: bytes = self._client().logs(entry.ref, tail=tail, timestamps=True)
        except (DockerException, requests.RequestException) as exc:
            raise _translate(exc, entry.ref) from exc
        return output.decode("utf-8", "replace")

    def _act(self, ref: str, action: Action, **options: int) -> None:
        self._require(ref)
        try:
            getattr(self._client(), action)(ref, **options)
        except requests.ReadTimeout as exc:
            raise BackendUnavailable(f"docker: no answer in time; the {action} may still complete") from exc
        except (DockerException, requests.RequestException) as exc:
            raise _translate(exc, ref) from exc

    def _require(self, ref: str) -> None:
        if self._inspect(ref) is None:
            raise ServiceError(_not_found(ref))

    def _inspect(self, ref: str) -> dict[str, Any] | None:
        """None if there is no container with exactly this name.

        Docker falls back to ID prefixes: when a container "db" is missing, "db" also finds any container whose ID
        starts with db.
        """
        try:
            container: dict[str, Any] = self._client().inspect_container(ref)
        except NotFound:
            return None
        except (DockerException, requests.RequestException) as exc:
            raise _translate(exc, ref) from exc
        return container if container.get("Name") == f"/{ref}" else None

    def _client(self) -> docker.APIClient:
        """Connects on first use, because Docker may start later, and again after a failure."""
        with self._lock:
            if self._cached_client is None:
                try:
                    self._cached_client = self._connect()
                except DockerException as exc:
                    # Creating the client calls GET /version and hides an HTTP error in the cause.
                    cause = exc.__cause__ if isinstance(exc.__cause__, APIError) else exc
                    raise _translate(cause) from exc
            return self._cached_client


def _not_found(ref: str) -> str:
    return f"container '{ref}' not found"


def _translate(exc: Exception, ref: str | None = None) -> ServiceError:
    """The text of most of these exceptions contains the request URL, so it goes to the log only."""
    if not isinstance(exc, APIError):  # check this first: APIError is also a RequestException
        log.warning("docker: %s", exc)
        return BackendUnavailable("docker: cannot reach the API")
    if isinstance(exc, NotFound) and ref is not None:
        return ServiceError(_not_found(ref))
    status = exc.status_code
    if status in (403, 405):
        what = f"access to '{ref}'" if ref else "GET /version"
        return BackendDenied(f"docker: the socket proxy refused {what}; check CONTROLLED_CONTAINERS")
    if status in (502, 503, 504):
        log.warning("docker: %s", exc)
        return BackendUnavailable("docker: cannot reach the API")
    explanation = str(exc.explanation or f"HTTP {status}")[:MAX_EXPLANATION]
    return ServiceError(f"docker: {ref}: {explanation}" if ref else f"docker: {explanation}")


def _seconds_since(value: str | None) -> int | None:
    if not value or value.startswith("0001-01-01"):  # never started
        return None
    try:
        started = datetime.fromisoformat(value)
        return max(0, int((datetime.now(UTC) - started).total_seconds()))
    except (ValueError, TypeError):  # TypeError: no time zone
        return None
