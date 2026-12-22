# Design

compose-control is a fixed-registry control API over Docker and Kubernetes. This file is the contract for the code:
where it gives a value, name or shape, use exactly that. Everything else is the implementer's choice.

## Changes from the original

It is extracted from a private project. Kept: the HTTP paths and JSON shapes for services, DNS and overview, the
orchestrator protocol, bearer auth, the guard that runs before the body is read, the bounded request head. Deliberate
changes:

| Original | Here | Why |
|---|---|---|
| guard covers `/api/` | guard covers everything but `/healthz` | a new route cannot be public by accident |
| some Docker errors give 409, others 500 | 409, 502 or 503 (see [Errors](#errors)) | a client can tell "refused" from "down" |
| one failing backend breaks the list with 500 | entries become `unknown` | the list is most useful during an outage |
| Prometheus failure gives 500 | `null` values | the service counts are still correct |
| image name comes from an image lookup | `Config.Image` from the container | no `/images` access; also works when the image was removed |
| Docker client connects at import | on first use, retried | Docker may start after the API |
| Docker may resolve a name as the start of a container ID | the name must match exactly | see [DockerAdapter](#dockeradapter) |
| uptime also for stopped containers | only while running | time since the last start is not uptime |
| AdGuard and Prometheus always on | off unless configured | no private defaults |

## File layout

```
pyproject.toml                         hatchling, src layout, extra "kubernetes", dependency group "dev", tool config
uv.lock                                locked versions
src/compose_control/__init__.py        empty
src/compose_control/__main__.py        main(): settings, registry, adapters, app, server; exit code 2 on ConfigError
src/compose_control/settings.py        Settings and load_settings()
src/compose_control/registry.py        ServiceEntry and load_registry()
src/compose_control/errors.py          ConfigError, ServiceError and subclasses, IntegrationError
src/compose_control/models.py          pydantic response models
src/compose_control/orchestrator.py    Orchestrator protocol, ServiceManager
src/compose_control/docker_adapter.py  DockerAdapter
src/compose_control/k8s_adapter.py     KubernetesAdapter; the only module that imports kubernetes
src/compose_control/adguard.py         AdGuardClient
src/compose_control/metrics.py         PrometheusClient, PowerClient, collect_metrics()
src/compose_control/guard.py           ApiGuard (ASGI middleware)
src/compose_control/api.py             create_app() and the routes
src/compose_control/server.py          BoundedHeadProtocol and serve()
src/compose_control/openapi.py         prints the schema; run with python -m compose_control.openapi
tests/conftest.py                      app factory, token, registry fixtures
tests/fakes/docker.py                  FakeDocker: in-memory low-level client
tests/fakes/kubernetes.py              FakeCluster with AppsV1Api and CoreV1Api methods
tests/test_*.py                        see Tests
tests/kind/{sample.yaml,setup.sh,test_kind.py}     CI only
tests/compose/{demo.yml,smoke.sh}                   CI only
deploy/kubernetes/rbac.yaml            service account, Role, RoleBinding
docs/design.md, docs/openapi.json      this file; generated schema
scripts/scrub_check.py                 check for private details
Dockerfile, .dockerignore, docker-compose.yml, services.example.yaml, .env.example
README.md, CHANGELOG.md, SECURITY.md, LICENSE, .gitignore
.github/{workflows/ci.yml,workflows/release.yml,dependabot.yml,ISSUE_TEMPLATE/}
```

`.gitignore` includes `.env` and `services.yaml`. No module has side effects on import.

Runtime dependencies: `fastapi`, `uvicorn`, `httptools`, `docker>=7.2,<8`, `httpx`, `PyYAML`, `pydantic>=2`; extra:
`kubernetes>=37.0.3,<38`. The dev group has `httpx2`, which Starlette's test client wants. Use plain `uvicorn` without `[standard]`: there are no WebSockets and no reloader. Keep an
upper bound on `uvicorn` (`<0.59` now), because the server subclasses its protocol class; that class was checked by hand
against 0.58.0. The project version is `0.1.0.dev0` until the first release. Do not publish to PyPI.

## Python API

```python
# settings.py
@dataclass(frozen=True)
class AdGuardSettings:
    url: str
    username: str
    password: str = field(repr=False)

@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    services_file: Path
    bind_host: str
    bind_port: int
    adguard: AdGuardSettings | None
    prometheus_url: str | None
    prometheus_instance: str | None
    prometheus_disk_mount: str
    power_url: str | None

def load_settings(env: Mapping[str, str]) -> Settings: ...        # raises ConfigError
def services_file(env: Mapping[str, str]) -> Path: ...            # lets main() check the registry despite bad settings

# registry.py
class ServiceEntry(BaseModel):                                    # frozen, extra="forbid", strict
    name: str
    kind: Literal["docker", "k8s"]
    ref: str
    label: str                                                    # default: name
    group: str = "other"

def load_registry(path: Path) -> tuple[ServiceEntry, ...]: ...    # raises ConfigError

# errors.py
class ConfigError(Exception):
    problems: list[str]
class ServiceError(Exception): status_code = 409
class BackendDenied(ServiceError): status_code = 502
class BackendUnavailable(ServiceError): status_code = 503
class IntegrationError(Exception): ...                            # becomes 502 on the DNS routes

# orchestrator.py
class Orchestrator(Protocol):
    def status(self, entry: ServiceEntry) -> ServiceStatus: ...   # a missing service is a status, not an error
    def restart(self, entry: ServiceEntry) -> None: ...
    def start(self, entry: ServiceEntry) -> None: ...
    def stop(self, entry: ServiceEntry) -> None: ...
    def logs(self, entry: ServiceEntry, tail: int) -> str: ...
    # every method may raise ServiceError

def make_status(entry: ServiceEntry, state: State, *, health: Health = "none", uptime_seconds: int | None = None,
                image: str | None = None, message: str | None = None) -> ServiceStatus: ...   # for the adapters

class ServiceManager:
    def __init__(self, registry: Sequence[ServiceEntry], adapters: Mapping[str, Orchestrator]) -> None: ...
    def get(self, name: str) -> ServiceEntry: ...                 # raises KeyError
    def status(self, entry: ServiceEntry) -> ServiceStatus: ...   # ServiceError becomes state "unknown"
    def status_all(self) -> list[ServiceStatus]: ...
    def act(self, entry: ServiceEntry, action: Literal["restart", "start", "stop"]) -> None: ...
    def logs(self, entry: ServiceEntry, tail: int) -> str: ...

# docker_adapter.py
class DockerAdapter:
    def __init__(self, client_factory: Callable[[], docker.APIClient] | None = None) -> None: ...

# k8s_adapter.py
class KubernetesAdapter:
    def __init__(self, apps: AppsV1Api, core: CoreV1Api,
                 now: Callable[[], datetime] = ...) -> None: ...
    @classmethod
    def from_environment(cls) -> "KubernetesAdapter": ...         # raises ConfigError

# adguard.py, metrics.py: transport is for tests (httpx.MockTransport)
class AdGuardClient:
    def __init__(self, settings: AdGuardSettings, transport: httpx.BaseTransport | None = None) -> None: ...
    def set_protection(self, enabled: bool) -> Protection: ...
    def stats(self) -> DnsStats: ...
    def flush_cache(self) -> None: ...
class PrometheusClient:
    def __init__(self, url: str, instance: str | None, disk_mount: str,
                 transport: httpx.BaseTransport | None = None) -> None: ...
    def usage(self) -> tuple[Usage, Usage]: ...                   # memory, disk
class PowerClient:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None) -> None: ...
    def watts(self) -> float | None: ...

# api.py, server.py
def create_app(*, token: str, services: ServiceManager, adguard: AdGuardClient | None = None,
               prometheus: PrometheusClient | None = None, power: PowerClient | None = None) -> FastAPI: ...
def serve(app: ASGIApp, host: str, port: int) -> None: ...
```

`__main__.py` creates an adapter only for the kinds the registry uses. It imports `k8s_adapter` only for `k8s`; if that
fails with `ImportError`, the error is `services.yaml uses kind "k8s", but the kubernetes package is not installed:
pip install '.[kubernetes]'`.

## HTTP contract

| Method and path | Response model | Errors |
|---|---|---|
| `GET /healthz` | `Ok` | |
| `GET /api/services` | `ServiceList` | 401 |
| `GET /api/services/{name}` | `ServiceStatus` | 401 404 |
| `POST /api/services/{name}/{restart,start,stop}` (three routes) | `ActionResult` | 401 404 409 502 503 |
| `GET /api/services/{name}/logs?tail=` (1 to 2000, default 200) | `ServiceLogs` | 401 404 409 422 502 503 |
| `POST /api/dns/pause`, `POST /api/dns/resume` | `Protection` | 401 501 502 |
| `GET /api/dns/stats` | `DnsStats` | 401 501 502 |
| `POST /api/dns/flush-cache` | `Ok` | 401 501 502 |
| `GET /api/overview` | `Overview` | 401 |

```python
State = Literal["running", "exited", "restarting", "created", "paused", "removing", "dead", "missing", "unknown"]
Health = Literal["healthy", "unhealthy", "starting", "none"]

class Ok:             ok: Literal[True]
class ErrorBody:      detail: str
class ServiceStatus:  name: str; label: str; group: str; kind: Literal["docker", "k8s"]; state: State; health: Health
                      uptime_seconds: int | None; image: str | None; message: str | None
class ServiceList:    services: list[ServiceStatus]
class ActionResult:   ok: Literal[True]; service: str; action: Literal["restart", "start", "stop"]
class ServiceLogs:    service: str; logs: str
class Protection:     protection_enabled: bool
class DnsStats:       protection_enabled: bool | None; running: bool | None; dns_queries: int | None
                      blocked: int | None; blocked_percent: float | None; top_blocked: list[dict[str, int]]
class ServiceCounts:  up: int; down: int; total: int
class Usage:          used_percent: float | None; total_gb: float | None; used_gb: float | None
class Overview:       services: ServiceCounts; cpu_watts: float | None; memory: Usage; disk_data: Usage
```

All fields are always present; an unknown value is `null`. No request has a body. Routes are plain `def` functions,
because all clients block. The exception is `/healthz`, which is `async def`: it must answer while slow backend calls
occupy the whole thread pool. The app is created with `redirect_slashes=False`.

### Errors

`{"detail": "<text>"}` everywhere, except FastAPI's own 422 list and the plain-text 500 for an unexpected exception.

- 401 `invalid token`, with `WWW-Authenticate: Bearer`
- 404 `unknown service '<name>'`
- 409, 502, 503 from `ServiceError.status_code`, through one exception handler
- 501 `adguard is not configured`. The DNS routes always exist, so the schema does not depend on the configuration, and
  501 cannot be confused with a mistyped path.

Error texts contain the service's `ref` and the backend's short explanation. They never contain request URLs, headers,
credentials or the `repr` of an exception. Unexpected exceptions are logged. When an action times out, the text says that
it may still complete.

### Overview

`up` counts entries whose state is `running`, `down` all others. Prometheus queries, where `SEL` is
`instance="<PROMETHEUS_INSTANCE>"` or nothing:

- `node_memory_MemAvailable_bytes{SEL}`, `node_memory_MemTotal_bytes{SEL}`
- `node_filesystem_avail_bytes{SEL,mountpoint="<PROMETHEUS_DISK_MOUNT>"}`, `node_filesystem_size_bytes{...}`

Values are rounded to one decimal, GB is 1e9 bytes. An empty result is `null`. More than one series is also `null`, with
a log line that says to set `PROMETHEUS_INSTANCE`: picking one would show a random machine. The first failed query ends
the Prometheus part, so an outage costs one timeout (3 s) and not four. The power endpoint returns `{"watts": <number>}`;
anything else is `null`.

### AdGuard Home

Basic auth, 10 s timeout, no redirects.

- pause and resume: `POST /control/protection` with `{"enabled": <bool>, "duration": 0}`
- stats: `GET /control/status` (`protection_enabled`, `running`) and `GET /control/stats` (`num_dns_queries`,
  `num_blocked_filtering`, first five of `top_blocked_domains`). `blocked_percent` has one decimal and is `null` without
  queries.
- flush: `POST /control/cache_clear`

A network error, a non-2xx status or an unexpected body raises `IntegrationError` with a fixed text
(`adguard: not reachable`, `adguard: HTTP 403`, `adguard: unexpected answer`).

## OpenAPI

Every route has a response model, declared error responses, the bearer scheme and an operation ID equal to the function
name. `info.version` is the API version `"1"`, not the package version, so a release does not change the file.

**Decision: the app serves no schema and no documentation pages** (`docs_url`, `redoc_url` and `openapi_url` are
`None`). `docs/openapi.json` is generated, committed and checked by CI.

- The original's `/docs` page loads JavaScript from a CDN and has a field for the token, so
  third-party code would run next to a credential that can stop services.
- The schema is not secret, since this repository is public. Serving it with auth would protect nothing, and
  serving it without auth would add a second public route and tell a scanner what it has found.
- A committed file shows contract changes in a review, and client generators can use it without a running server.

`openapi.py` builds the app with an empty registry and no integrations and prints
`json.dumps(app.openapi(), indent=2, sort_keys=True)` plus a newline.

## Start-up validation

`load_settings` and `load_registry` each collect all their problems; `main()` prints both lists to stderr, one line per
problem, and exits with 2. Values of secrets are never printed. An empty variable counts as not set.

Settings:

- `CONTROL_API_TOKEN` matches `[\x21-\x7e]{32,}`. The length is a floor against guessing, since there is no rate limit.
- `BIND_PORT` is 1 to 65535.
- URLs are `http` or `https` with a host, a valid port and without user info (credentials in a URL end up in logs).
- AdGuard: all three variables or none; name the missing ones.
- `PROMETHEUS_INSTANCE` and `PROMETHEUS_DISK_MOUNT` contain no `"`, `\` or control character, because they go into a
  query.

Registry, read with `yaml.safe_load`:

- Patterns below must match the whole value (`re.fullmatch`; `$` would accept a trailing newline).
- The file exists, is a file, is readable and parses. If it is a directory, say that Docker creates one when the mounted
  file is missing.
- The document is a non-empty list of mappings. Unknown fields are errors, so a typo in `label` is noticed.
- `name`: `[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?`, unique.
- `ref` for docker: `[a-zA-Z0-9][a-zA-Z0-9_.-]+`, Docker's own rule. For k8s: exactly one `/`, a DNS label of at most 63
  characters, then a DNS subdomain of at most 253.
- `label` and `group` are non-empty strings.

Format: `services.yaml: entry 3 (grafana): kind: must be "docker" or "k8s"`. Entries count from 1; the name is left out
when it is missing.

An unreachable Docker or Kubernetes API is not a start-up error. A missing or invalid kubeconfig is.

## Request handling

`ApiGuard` is a pure ASGI middleware around the whole app:

1. `lifespan` passes through. Any scope type other than `http` is dropped.
2. The exact path `/healthz` passes through.
3. Bearer token: scheme case-insensitive, `hmac.compare_digest` on the encoded bytes. Failure is a 401 with
   `Connection: close`, sent without calling `receive`. The comparison can reveal the token's length, which is harmless
   with 32 or more characters.
4. `Content-Length` above 16 KiB is a 413 with `Connection: close`.
5. Otherwise `receive` is wrapped and counts bytes; above 16 KiB it raises `HTTPException(413)` with `Connection: close`.
   It must be an `HTTPException`: FastAPI turns other errors during body parsing into a 400.

Point 5 protects routes that do not exist yet: no current route reads a body. The reason for a middleware at all is that
FastAPI reads the body before it runs dependencies. The routes under `/api` also carry a `require_token` dependency
(`HTTPBearer(auto_error=False)`), which puts the scheme in the schema and is a second check.

`BoundedHeadProtocol` subclasses uvicorn's `HttpToolsProtocol`, because uvicorn's httptools parser has no limit on the
request head and its h11 parser is slow enough with 1-byte chunks to block the event loop. Keep the original logic:

- `MAX_HEAD = 64 KiB` of data without a completed head or any body data: 400 and close. This also covers endless trailers.
- `MAX_IGNORED = 64 KiB` of body after the response is complete: close.

`serve()` calls `uvicorn.run(app, host=host, port=port, http=BoundedHeadProtocol, ws="none")`. Nothing else may start the
app in the image; a plain `uvicorn` command has no head limit.

## ServiceManager

`status_all` goes through the registry in order, one at a time. When an adapter raises `BackendUnavailable`, the remaining
entries of the same kind get `unknown` with the same message and are not asked, so an unreachable backend costs one
timeout per request. An `unknown` status has health `none` and `null` uptime and image.

## DockerAdapter

It uses the low-level client (`docker.from_env(timeout=10).api`) and passes the registry's `ref` in every call. The
high-level `Container` object uses the 64-digit ID after the first call, and a proxy cannot match that against an
allowlist of names.

- The client is created on first use under a lock, and cached only on success: creating it already calls `GET /version`.
- Every method starts with `inspect_container(ref)` and checks that `Name` is `/<ref>`. Otherwise the container counts
  as not found. Without this check Docker falls back to ID prefixes: if a container named `db` is missing, `stop db`
  would stop any container whose ID starts with `db`. A container that is replaced between the check and the action is a
  tolerated race.
- `status`: State from `State.Status` (a value not in `State` gives `unknown` and a message), health
  from `State.Health.Status` or `none`, image from `Config.Image`. Uptime from `State.StartedAt` only while the status is
  `running`; the value has nanoseconds, and `0001-01-01` means never.
- `restart` and `stop` use `timeout=15`. `start` on a running and `stop` on a stopped container succeed (Docker answers
  304).
- `logs`: `tail`, `timestamps=True`, decoded as UTF-8 with replacement.

| Exception | Result |
|---|---|
| `NotFound`, or another `Name` | `status`: `missing` with a message; otherwise `ServiceError` `container '<ref>' not found` |
| `APIError` 403 or 405 | `BackendDenied`, text points to `CONTROLLED_CONTAINERS` |
| `APIError` 502, 503 or 504 | `BackendUnavailable`; the proxy answers 502 with an empty body when the Docker daemon is down |
| other `APIError` | `ServiceError` with `explanation`, or `HTTP <code>` if that is empty |
| other `DockerException`, `requests.RequestException` | `BackendUnavailable` |

`APIError` is a subclass of both classes in the last row, so it is handled first. An error while the client is created is
always a plain `DockerException`; when its `__cause__` is an `APIError`, the rows above apply to that cause. Otherwise a
proxy that refuses `GET /version` would look like an outage.

### Socket proxy

Calls made by docker-py 7.2.0, recorded through the real proxy image and a fake daemon. Restart, stop, start and logs
come after the `.../json` request of the name check:

| Operation | Requests |
|---|---|
| first use | `GET /version` |
| status | `GET /v1.51/containers/<ref>/json` |
| restart, stop | `POST /v1.51/containers/<ref>/restart?t=15`, `.../stop?t=15` |
| start | `POST /v1.51/containers/<ref>/start` |
| logs | `GET /v1.51/containers/<ref>/logs?...`, then `.../json` (to see whether it has a TTY) |

The API version follows the daemon (`v1.51` is an example). The example uses `wollomatic/socket-proxy:1.14.0`, which
matches the method and a regular expression on the path without the query. It puts `^` and `$` around the text as it is,
so the outer parentheses around the alternatives are needed:

```yaml
command:
  - '-listenip=0.0.0.0'
  - '-allowfrom=compose-control'
  - '-allowGET=(/version|/v1\.[0-9]+/containers/(${CONTROLLED_CONTAINERS:?set it in .env})/(json|logs))'
  - '-allowPOST=/v1\.[0-9]+/containers/(${CONTROLLED_CONTAINERS})/(start|stop|restart)'
```

With these rules the proxy answered 403 or 405 to container lists, `archive`, `exec`, `DELETE`, other containers, and
paths with `..` or `%2f`. `CONTROLLED_CONTAINERS` is a regular expression, so `.env.example` says that a dot in a name
is written `[.]`. The proxy checks the text of the path only. The exact-name check is in the adapter, so someone who
controls the API process could still use the ID-prefix fallback for a listed name whose container does not exist.

The better-known `tecnativa/docker-socket-proxy` was not chosen. Status and logs need `CONTAINERS=1` there, and its rule
(v0.6.0) then allows every `GET` below `/containers` for every container. That includes `archive` and `export`, which
read files out of any container.

`docker-compose.yml`:

- `socket-proxy`: the image above, `user: "65534:${DOCKER_GID:?...}"`, the socket mounted `:ro` (this protects the socket
  file; it does not make the Docker API read-only), only on the network `docker-api` with `internal: true`, no ports.
- `compose-control`: `build: .` and `image: ghcr.io/yuwoii/compose-control:${COMPOSE_CONTROL_VERSION:-latest}`,
  `env_file: .env`, `./services.yaml:/config/services.yaml:ro`, `environment` with `DOCKER_HOST:
  tcp://socket-proxy:2375`, `BIND_HOST: 0.0.0.0`, `BIND_PORT: 9700` and `SERVICES_FILE: /config/services.yaml` (these
  win over `.env`, so a value there cannot break the port mapping), `tmpfs: /tmp` (the kubernetes client writes
  certificates from a kubeconfig there), port `${PUBLISH_ADDRESS:-127.0.0.1}:9700:9700`, on `docker-api` and the default
  network.
- Both: `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, a memory limit, `restart: unless-stopped`.

## KubernetesAdapter

Configuration: if `KUBECONFIG` is not set and `KUBERNETES_SERVICE_HOST` is, `load_incluster_config`; otherwise
`load_kube_config(persist_config=False)`. Load into an own `Configuration`, not the global default, and set `retries =
False` on it, or urllib3 repeats each timeout. Every call has `_request_timeout=(3, 10)`. A kubeconfig that
cannot be loaded is a `ConfigError`; YAML and structure errors are reported without details, because their text can quote
a credential. A kubeconfig that runs an `exec` plugin does not work in the image, which has no such programs.

Only these calls are used: `read_namespaced_deployment`, `patch_namespaced_deployment`, `list_namespaced_pod`,
`read_namespaced_pod_log`. A `dict` body is sent as a strategic merge patch, where `null` removes an annotation.

The **main container** is the one named in the pod template's annotation `kubectl.kubernetes.io/default-container` if it
exists, otherwise the first. The **pods** are those that match `spec.selector` (labels and expressions). Pods with a
deletion timestamp are ignored for status and used for logs.

### Status

`desired` is `spec.replicas` (absent means 1), `ready` is `status.readyReplicas` or 0. `rolling` is true when
`observedGeneration < metadata.generation`, `updatedReplicas < desired` or `status.replicas > updatedReplicas`. `failed` is
true when the condition `Progressing` is `False`, or a main container waits with `CrashLoopBackOff`, `ImagePullBackOff`,
`ErrImagePull`, `InvalidImageName`, `CreateContainerConfigError` or `CreateContainerError`. `<reason>` is that of the
container if there is one, otherwise that of the condition. First match wins:

| Condition | state | health | message |
|---|---|---|---|
| Deployment not found | `missing` | `none` | `deployment '<ref>' not found` |
| `desired == 0` | `exited` | `none` | `scaled to 0` |
| `failed` | `running` if `ready > 0`, else `restarting` | `unhealthy` | `<ready>/<desired> ready: <reason>` |
| `rolling` | `running` if `ready > 0`, else `restarting` | `starting` | `<ready>/<desired> ready` |
| `ready >= desired` | `running` | `healthy` | `null` |
| otherwise | `running` if `ready > 0`, else `restarting` | `unhealthy` | `<ready>/<desired> ready` |

`image` is the main container's image in the template. `uptime_seconds` counts from the latest `startedAt` among the
running main containers: every replica has been up for at least that long, and it drops after a restart. It is `null` when
none runs. Pods are not listed when `desired == 0`.

### Actions

The replica count is kept in the Deployment annotation `compose-control/replicas-before-stop`. It is stored in the cluster
because compose-control has no state of its own and may be replaced while a service is stopped.

- **stop**: read the Deployment. If `desired == 0`, do nothing, so a second stop cannot overwrite the count with 0.
  Otherwise send one patch with the annotation, `spec.replicas: 0` and the `metadata.resourceVersion` that was read.
- **start**: read. If `desired > 0`, do nothing. Otherwise one patch with the stored count, the annotation set to `null`
  and the `resourceVersion`. If the annotation is missing or does not match `[1-9][0-9]{0,3}`, use 1 and log it.
- **restart**: read. If `desired == 0`, do what start does, as `docker restart` does for a stopped container. If
  `spec.paused` is true, `ServiceError` `rollout is paused`, as kubectl refuses too. Otherwise patch the pod template
  annotation `kubectl.kubernetes.io/restartedAt` with the current UTC time in RFC 3339, with microseconds so that two
  restarts within a second are two changes. No `resourceVersion` here.

If someone scales the Deployment by hand after a `stop`, the annotation stays until the next `stop` or `start`. If they
scale it back to 0, `start` uses that old count. This is accepted.

A patch with a `resourceVersion` can fail with 409 when the object changed in between; status updates count too. Read and
decide again, at most 3 attempts, then `ServiceError` `deployment '<ref>' keeps changing, try again`.

Actions return when the API server has accepted the patch. Waiting for a rollout could take minutes and would hold the
request open.

**HPA.** The adapter does not read or change it. Kubernetes documents that an HPA whose minimum is above 0 stops scaling
a target at 0 replicas, so a stop holds, and `start` makes it active again. With a minimum of 0 (enabled by default
since Kubernetes 1.37, object and external metrics only) the HPA itself may scale to 0, which shows as `exited`. While
the HPA is active the stored count is what it had chosen. Controllers that enforce `replicas` themselves (GitOps tools,
KEDA) can undo a stop; the README says so.

### Logs

1. List the pods, newest first, at most 10. None: `ServiceError` `no pods for '<ref>'`.
2. Read `tail` lines with timestamps from the main container of each. Pass `_preload_content=False`, decode `.data` as
   UTF-8 with replacement and release the connection: by default the client decodes strictly, and one invalid byte in a
   log raises `UnicodeDecodeError`. HTTP errors still raise `ApiException`.
3. Skip a pod that answers 400 (container not started) or 404 (pod gone). If all are skipped: `ServiceError`
   `no logs yet for '<ref>'`. Any other error fails the request.
4. One pod: return its text unchanged. Several: merge by timestamp, insert `[<pod>] ` after the timestamp, keep the last
   `tail` lines. Compare parsed times, not text: fractions have different lengths and nodes may use other offsets. A line
   without a valid timestamp stays behind the line before it and gets `[<pod>] ` at its start.

### Errors

| Cause | Result |
|---|---|
| 404 on the Deployment | `status`: `missing`; otherwise `ServiceError` `deployment '<ref>' not found` |
| 401, 403 | `BackendDenied` with verb and resource, e.g. `kubernetes: not allowed to patch deployments in 'apps'` |
| 429, 5xx, `urllib3.exceptions.HTTPError` | `BackendUnavailable`; after a read timeout or 504 of a patch with the text that it may still complete |
| `ApiException` with status 0 | `BackendUnavailable`; the client reports TLS errors and unknown content types this way |
| other `ApiException` | `ServiceError` with `message` from the JSON body, or `HTTP <code>` |
| `ValueError`: invalid JSON or `pydantic.ValidationError` (client 37 validates answers) | `ServiceError` `kubernetes: unexpected answer`, details in the log |

A 403 for one namespace must not mark the other entries, which is why only `BackendUnavailable` ends `status_all` early.

### RBAC

`deploy/kubernetes/rbac.yaml` contains the namespace and service account `compose-control`, and for the example namespace
`apps` a Role and RoleBinding with:

```yaml
rules:
  - { apiGroups: [apps], resources: [deployments], resourceNames: [web], verbs: [get, patch] }
  - { apiGroups: [""], resources: [pods], verbs: [list] }
  - { apiGroups: [""], resources: [pods/log], verbs: [get] }
```

A comment explains that the Role is repeated per namespace, that pod names are not known in advance, so logs of all pods
in the namespace are readable, and that `patch` on a Deployment allows changing its image. The `scale` subresource would
be narrower for stop and start, but restart needs `patch` anyway, and one patch keeps count and annotation in step.

## Image

Multi-stage on `python:3.12-slim`. The build stage uses the pinned `uv` image and `uv sync --frozen --no-dev
--no-editable --extra kubernetes`; the final stage has only the virtual environment, `USER 10001:10001`,
`BIND_HOST=0.0.0.0`, a `HEALTHCHECK` on `/healthz` at `BIND_PORT` with the standard library, and `CMD ["python", "-m",
"compose_control"]`. There is one image for both kinds: the extra costs space but is never imported for Docker-only use.

## Tests

`uv run pytest` needs no Docker, cluster or network. Tests marked `kind` are deselected by default. Write each test so that
it fails if the behaviour is removed.

- **settings, registry**: each rule above once; several problems in one run are all reported; the token never appears in
  an error or a `repr`; `services.example.yaml` loads.
- **guard**: 401 for missing, wrong, non-ASCII and `Basic` credentials without a call to `receive`; 413 by header and by
  counting (on a small test app with a body); every operation in the schema except `GET /healthz` answers 401 without a
  token, and so do unknown paths; `/docs`, `/redoc`, `/openapi.json` answer 404 with one.
- **server**: start `python -m compose_control` in a subprocess on a free port of 127.0.0.1 with a temporary registry.
  Endless tiny headers, one endless line, endless trailers and an endless body after the response are cut off, and
  `/healthz` still answers afterwards; a 16 kB cookie works; 180,000 one-byte chunks cost less than 2 s of CPU time; a
  small unread body keeps the connection usable. Bad configuration exits with 2.
- **docker**: states, health, uptime parsing, every error row, retry after a failed first connection, a refused
  `GET /version`, and no action when Docker returns a container with another name (ID prefix). One test runs real
  docker-py against a fake daemon on a Unix socket and checks each recorded request against the patterns in
  `docker-compose.yml`.
- **kubernetes**: `FakeCluster` keeps `resourceVersion`, merges patches and can inject errors and concurrent changes.
  Every status row, stop/stop/start keeps the count, a conflict during stop, 3 conflicts, a missing or invalid
  annotation, restart while stopped and while paused, log merging, skipped pods, invalid UTF-8 in a log, every error
  row. The rules in `rbac.yaml` are exactly the calls the adapter makes. The real client runs against a local HTTP
  server, which checks path, content type and body of the requests; also both ways to configure it and broken kubeconfigs.
- **api**: `/healthz` answers while every worker thread is blocked, response shapes, error codes, `unknown` entries when
  a backend is down, one call only to a dead backend, 501 without AdGuard, `null` metrics without or with a broken
  Prometheus, several series.
- **optional extra**: a subprocess in which importing `kubernetes` fails runs the Docker path, and a `k8s` entry gives the
  documented start-up error.
- **openapi**: `docs/openapi.json` equals the generated schema.

**Compose smoke test** (`tests/compose/smoke.sh`, CI only): start the example plus one demo container that prints a line
per second and one that is not listed. Through the API: status, logs, stop, status `exited`, start, restart. From the
compose-control container, because the proxy accepts no other: `/containers/json`, `/containers/<demo>/archive` and `inspect` of the unlisted
container are refused.

**kind test** (`tests/kind`, CI only): `setup.sh` applies `rbac.yaml` and a two-replica `web` Deployment in `apps`, and
writes a kubeconfig with a token of the service account to the path it is given. It refuses a context that is not a kind
cluster. `test_kind.py` uses only that kubeconfig: running and healthy; logs from both pods; restart replaces the pods;
stop, stop, start returns to 2; a Deployment outside `resourceNames` gives 502; a missing Deployment that RBAC allows
gives `missing` (`setup.sh` adds its name to a copy of the Role).

## CI

`ci.yml` runs on pushes to `main`, pull requests and `workflow_call`, with `permissions: contents: read`:

| Job | Steps |
|---|---|
| `test` | `uv sync --frozen --all-extras`, ruff check and format, mypy, pytest, regenerate the schema and `git diff --exit-code` |
| `docker-only` | `uv sync --frozen` without extras, then pytest; the Kubernetes tests skip themselves |
| `compose` | `tests/compose/smoke.sh`, which writes a `.env`, builds the image and starts the example |
| `kind` | `uv sync --frozen --all-extras`, `helm/kind-action@v1`, `tests/kind/setup.sh <file>`, `pytest -m kind` with `KUBECONFIG=<file>` |
| `scrub` | full history, `scripts/scrub_check.py --history` with the secret `SCRUB_PRIVATE_PATTERNS`; `--require-private` only on pushes to `main` that are not from dependabot |

Actions (majors current in December 2026): `actions/checkout@v7`, `docker/setup-buildx-action@v4`,
`docker/build-push-action@v7`, `docker/login-action@v4`, `docker/metadata-action@v6`, `docker/setup-qemu-action@v4`.
`astral-sh/setup-uv` has no major tag any more, so pin a full version (`@v10.4.2`).

`release.yml` runs only on tags `v*.*.*`: CI, then a multi-arch image (amd64, arm64) on GHCR, then a GitHub release with
the notes from the CHANGELOG. Only the image job gets `packages: write` and only the release job `contents: write`.
Dependabot, monthly: `uv`, `docker`, `docker-compose` (for the proxy image), `github-actions`.

## Build order

1. `pyproject.toml`, lock file, `errors`, `settings`, `registry`, `models`, with tests.
2. `orchestrator`, `docker_adapter`, the Docker fake and the recorded-request test.
3. `guard`, `api`, `openapi`, with tests; commit the schema.
4. `server`, `__main__` and the server tests.
5. `adguard`, `metrics` and their routes.
6. `k8s_adapter`, its fake, `rbac.yaml`.
7. Dockerfile, compose example, `.env.example`, `services.example.yaml`; build the image and start it once without a
   Docker socket: `/healthz` answers and entries are `unknown`.
8. CI, the compose and kind scripts, release workflow, CHANGELOG, SECURITY, issue templates.
9. Check every statement in the README against the code, and correct the README where they differ.
