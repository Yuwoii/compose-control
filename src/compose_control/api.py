from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from compose_control.adguard import AdGuardClient
from compose_control.errors import IntegrationError, ServiceError
from compose_control.guard import ApiGuard, token_matches
from compose_control.metrics import PowerClient, PrometheusClient, collect_metrics
from compose_control.models import (
    Action,
    ActionResult,
    DnsStats,
    ErrorBody,
    Ok,
    Overview,
    Protection,
    ServiceCounts,
    ServiceList,
    ServiceLogs,
    ServiceStatus,
)
from compose_control.orchestrator import ServiceManager
from compose_control.registry import ServiceEntry

DESCRIPTIONS = {
    401: "Token missing or wrong",
    404: "No service with that name in the registry",
    409: "The backend refused the action",
    501: "AdGuard Home is not configured",
    502: "The socket proxy, Kubernetes RBAC or AdGuard Home rejected the call, or AdGuard Home cannot be reached",
    503: "Docker or the Kubernetes API cannot be reached",
}


def _errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {code: {"model": ErrorBody, "description": DESCRIPTIONS[code]} for code in codes}


def create_app(
    *,
    token: str,
    services: ServiceManager,
    adguard: AdGuardClient | None = None,
    prometheus: PrometheusClient | None = None,
    power: PowerClient | None = None,
) -> FastAPI:
    bearer = HTTPBearer(auto_error=False)

    # ApiGuard has checked the token already. This puts the scheme in the schema and is a second check.
    def require_token(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> None:
        if credentials is None or not token_matches(credentials.credentials, token):
            raise HTTPException(401, "invalid token", {"WWW-Authenticate": "Bearer"})

    def find_entry(name: str) -> ServiceEntry:
        try:
            return services.get(name)
        except KeyError:
            raise HTTPException(404, f"unknown service '{name}'") from None

    def require_adguard() -> AdGuardClient:
        if adguard is None:
            raise HTTPException(501, "adguard is not configured")
        return adguard

    Entry = Annotated[ServiceEntry, Depends(find_entry)]
    AdGuard = Annotated[AdGuardClient, Depends(require_adguard)]

    def act(entry: ServiceEntry, action: Action) -> ActionResult:
        services.act(entry, action)
        return ActionResult(ok=True, service=entry.name, action=action)

    app = FastAPI(
        title="compose-control",
        description="Restart, start, stop and read the logs of the services in a fixed registry.",
        version="1",  # of the API, not of the package
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        generate_unique_id_function=lambda route: route.name,
    )
    app.add_middleware(ApiGuard, token=token)
    api = APIRouter(prefix="/api", dependencies=[Depends(require_token)], responses=_errors(401))

    @app.exception_handler(ServiceError)
    def service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, exc.status_code)

    @app.exception_handler(IntegrationError)
    def integration_error(_: Request, exc: IntegrationError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, 502)

    # The routes are plain functions because all clients block. This one is async, so that it answers while slow
    # backend calls occupy every worker thread.
    @app.get("/healthz")
    async def healthz() -> Ok:
        return Ok(ok=True)

    @api.get("/services")
    def list_services() -> ServiceList:
        return ServiceList(services=services.status_all())

    @api.get("/services/{name}", responses=_errors(404))
    def get_service(entry: Entry) -> ServiceStatus:
        return services.status(entry)

    @api.post("/services/{name}/restart", responses=_errors(404, 409, 502, 503))
    def restart_service(entry: Entry) -> ActionResult:
        return act(entry, "restart")

    @api.post("/services/{name}/start", responses=_errors(404, 409, 502, 503))
    def start_service(entry: Entry) -> ActionResult:
        return act(entry, "start")

    @api.post("/services/{name}/stop", responses=_errors(404, 409, 502, 503))
    def stop_service(entry: Entry) -> ActionResult:
        return act(entry, "stop")

    @api.get("/services/{name}/logs", responses=_errors(404, 409, 502, 503))
    def get_service_logs(entry: Entry, tail: Annotated[int, Query(ge=1, le=2000)] = 200) -> ServiceLogs:
        return ServiceLogs(service=entry.name, logs=services.logs(entry, tail))

    @api.post("/dns/pause", responses=_errors(501, 502))
    def pause_dns(adguard: AdGuard) -> Protection:
        return adguard.set_protection(False)

    @api.post("/dns/resume", responses=_errors(501, 502))
    def resume_dns(adguard: AdGuard) -> Protection:
        return adguard.set_protection(True)

    @api.get("/dns/stats", responses=_errors(501, 502))
    def get_dns_stats(adguard: AdGuard) -> DnsStats:
        return adguard.stats()

    @api.post("/dns/flush-cache", responses=_errors(501, 502))
    def flush_dns_cache(adguard: AdGuard) -> Ok:
        adguard.flush_cache()
        return Ok(ok=True)

    @api.get("/overview")
    def get_overview() -> Overview:
        states = [status.state for status in services.status_all()]
        up = states.count("running")
        cpu_watts, memory, disk = collect_metrics(prometheus, power)
        return Overview(
            services=ServiceCounts(up=up, down=len(states) - up, total=len(states)),
            cpu_watts=cpu_watts,
            memory=memory,
            disk_data=disk,
        )

    app.include_router(api)
    return app
