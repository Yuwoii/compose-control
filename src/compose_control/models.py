"""The JSON answers. A field that is unknown is null, never left out."""

from typing import Literal

from pydantic import BaseModel

Action = Literal["restart", "start", "stop"]
State = Literal["running", "exited", "restarting", "created", "paused", "removing", "dead", "missing", "unknown"]
Health = Literal["healthy", "unhealthy", "starting", "none"]


class Ok(BaseModel):
    ok: Literal[True]


class ErrorBody(BaseModel):
    detail: str


class ServiceStatus(BaseModel):
    name: str
    label: str
    group: str
    kind: Literal["docker", "k8s"]
    state: State
    health: Health
    uptime_seconds: int | None
    image: str | None
    message: str | None


class ServiceList(BaseModel):
    services: list[ServiceStatus]


class ActionResult(BaseModel):
    ok: Literal[True]
    service: str
    action: Action


class ServiceLogs(BaseModel):
    service: str
    logs: str


class Protection(BaseModel):
    protection_enabled: bool


class DnsStats(BaseModel):
    protection_enabled: bool | None
    running: bool | None
    dns_queries: int | None
    blocked: int | None
    blocked_percent: float | None
    top_blocked: list[dict[str, int]]


class ServiceCounts(BaseModel):
    up: int
    down: int
    total: int


class Usage(BaseModel):
    used_percent: float | None
    total_gb: float | None
    used_gb: float | None


class Overview(BaseModel):
    services: ServiceCounts
    cpu_watts: float | None
    memory: Usage
    disk_data: Usage
