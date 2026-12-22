import logging
from collections.abc import Mapping, Sequence
from typing import Protocol

from compose_control.errors import BackendUnavailable, ServiceError
from compose_control.models import Action, Health, ServiceStatus, State
from compose_control.registry import ServiceEntry

log = logging.getLogger(__name__)


class Orchestrator(Protocol):
    """What a backend has to offer. Every method may raise ServiceError."""

    def status(self, entry: ServiceEntry) -> ServiceStatus:
        """A service that does not exist has the state "missing"; it is not an error."""

    def restart(self, entry: ServiceEntry) -> None: ...

    def start(self, entry: ServiceEntry) -> None: ...

    def stop(self, entry: ServiceEntry) -> None: ...

    def logs(self, entry: ServiceEntry, tail: int) -> str: ...


def make_status(
    entry: ServiceEntry,
    state: State,
    *,
    health: Health = "none",
    uptime_seconds: int | None = None,
    image: str | None = None,
    message: str | None = None,
) -> ServiceStatus:
    return ServiceStatus(
        name=entry.name,
        label=entry.label,
        group=entry.group,
        kind=entry.kind,
        state=state,
        health=health,
        uptime_seconds=uptime_seconds,
        image=image,
        message=message,
    )


class ServiceManager:
    """Looks up registry entries and hands them to the adapter for their kind."""

    def __init__(self, registry: Sequence[ServiceEntry], adapters: Mapping[str, Orchestrator]) -> None:
        self._entries = {entry.name: entry for entry in registry}
        self._adapters = adapters

    def get(self, name: str) -> ServiceEntry:
        return self._entries[name]

    def status(self, entry: ServiceEntry) -> ServiceStatus:
        try:
            return self._adapters[entry.kind].status(entry)
        except ServiceError as exc:
            return make_status(entry, "unknown", message=str(exc))

    def status_all(self) -> list[ServiceStatus]:
        result = []
        down: dict[str, str] = {}  # kind -> message; an unreachable backend costs one timeout, not one per entry
        for entry in self._entries.values():
            if entry.kind in down:
                result.append(make_status(entry, "unknown", message=down[entry.kind]))
                continue
            try:
                result.append(self._adapters[entry.kind].status(entry))
            except ServiceError as exc:
                if isinstance(exc, BackendUnavailable):
                    down[entry.kind] = str(exc)
                result.append(make_status(entry, "unknown", message=str(exc)))
        return result

    def act(self, entry: ServiceEntry, action: Action) -> None:
        adapter = self._adapters[entry.kind]
        log.info("%s %s (%s %s)", action, entry.name, entry.kind, entry.ref)
        match action:
            case "restart":
                adapter.restart(entry)
            case "start":
                adapter.start(entry)
            case "stop":
                adapter.stop(entry)

    def logs(self, entry: ServiceEntry, tail: int) -> str:
        return self._adapters[entry.kind].logs(entry, tail)
