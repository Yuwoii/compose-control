# compose-control

[![CI](https://github.com/Yuwoii/compose-control/actions/workflows/ci.yml/badge.svg)](https://github.com/Yuwoii/compose-control/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A small HTTP API that can restart, start, stop and read the logs of the services you list in a file, and nothing else.

You write a registry (`services.yaml`) that gives each service a stable name. Clients such as a phone app, a chat bot
or a script use that name and one bearer token. They never see Docker or Kubernetes, so you can move a service from
one to the other by changing two fields in the registry, and the clients do not change.

**What it does**

- status, restart, start, stop and logs for Docker containers and Kubernetes Deployments in the registry
- optional: AdGuard Home protection on/off, statistics and cache flush
- optional: memory, disk and power figures from Prometheus and a power meter endpoint

**What it does not do**

- create, delete, update or configure containers, or run commands in them
- act on anything that is not in the registry; there is no endpoint to add an entry
- user accounts or per-service permissions: one token can do everything the API can do
- a web page, TLS or CORS

## How it works

```mermaid
flowchart LR
    client([app, bot or script]) -- "bearer token<br/>/api/services/web/restart" --> api
    subgraph compose [docker compose]
        api["compose-control<br/>(services.yaml)"] -- "internal network" --> proxy["socket proxy<br/>(allowlist)"]
    end
    proxy -- "listed containers only" --> docker[(Docker socket)]
    api -. "kind: k8s" .-> k8s[(Kubernetes API)]
    api -. optional .-> agh[(AdGuard Home)]
    api -. optional .-> prom[(Prometheus)]
```

The API looks up the name in the registry and passes the entry to the adapter for its `kind`. Details:
[docs/design.md](docs/design.md).

## Quick start

You need Docker with Compose v2.

```sh
git clone https://github.com/Yuwoii/compose-control.git && cd compose-control
cp .env.example .env && chmod 600 .env
cp services.example.yaml services.yaml
```

Set three values in `.env`:

```sh
# create one with: openssl rand -hex 32
CONTROL_API_TOKEN=
# the output of: stat -c '%g' /var/run/docker.sock
DOCKER_GID=
# names of the containers the proxy lets through
CONTROLLED_CONTAINERS=web|web-db
```

List the same containers in `services.yaml`:

```yaml
- { name: web,      kind: docker, ref: web,    label: Website,  group: apps }
- { name: database, kind: docker, ref: web-db, label: Database, group: storage }
```

Start it and call it:

```sh
docker compose up -d --build --wait
export TOKEN=...          # the value of CONTROL_API_TOKEN
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:9700/api/services
curl -H "Authorization: Bearer $TOKEN" -X POST http://127.0.0.1:9700/api/services/web/restart
```

If the first command fails, or the API answers `docker: cannot reach the API`:

- `docker compose logs compose-control` lists every mistake in `.env` and `services.yaml`. The program exits, and Docker
  keeps restarting it until they are corrected. The container runs as user 10001, so `services.yaml` must be readable for
  others (`chmod 644`).
- `docker compose logs socket-proxy` shows `permission denied` if `DOCKER_GID` is wrong.

After a change to `services.yaml`, run `docker compose up -d --force-recreate compose-control`. A new Docker container
must also be added to `CONTROLLED_CONTAINERS`.

Do not list compose-control or its socket proxy in the registry. The API would stop itself and could not start again.

## API

Everything except `GET /healthz` needs `Authorization: Bearer <token>`. The full schema is in
[docs/openapi.json](docs/openapi.json).

| Request | Answer |
|---|---|
| `GET /healthz` | `{"ok": true}`; says only that the process answers, not that Docker is reachable |
| `GET /api/services` | `{"services": [status, ...]}` in registry order |
| `GET /api/services/{name}` | one status |
| `POST /api/services/{name}/restart` (or `start`, `stop`) | `{"ok": true, "service": "web", "action": "restart"}` |
| `GET /api/services/{name}/logs?tail=200` | `{"service": "web", "logs": "..."}`; `tail` is 1 to 2000 lines |
| `POST /api/dns/pause`, `POST /api/dns/resume` | `{"protection_enabled": false}`; a pause lasts until you resume |
| `GET /api/dns/stats` | queries, blocked queries, top blocked domains |
| `POST /api/dns/flush-cache` | `{"ok": true}` |
| `GET /api/overview` | services up and down, `cpu_watts`, `memory`, `disk_data`; `null` for what is not configured or not reachable |

A status:

```json
{
  "name": "web", "label": "Website", "group": "apps", "kind": "docker",
  "state": "running", "health": "healthy", "uptime_seconds": 86400,
  "image": "nginx:1.29", "message": null
}
```

`state` is `running`, `exited`, `restarting`, `missing` or `unknown`, plus Docker's `created`, `paused`, `removing` and
`dead`. If a backend cannot be reached, its services are `unknown` with the reason in `message`; the list still works.
A Deployment is `running` when at least one replica is ready, `restarting` when none is, and `exited` when it is scaled
to 0; `message` says how many are ready if that is not all of them or a rollout is in progress.

A Docker container gets 15 seconds to stop before it is killed, so give `stop` and `restart` a client timeout of at least
30 seconds.

Errors are `{"detail": "..."}`:

| Code | Meaning |
|---|---|
| 401 | token missing or wrong |
| 404 | no service with that name in the registry |
| 409 | the backend refused the action, for example because the container does not exist |
| 413 | request body over 16 KiB |
| 422 | invalid `tail` (here `detail` is a list) |
| 501 | the AdGuard integration is not configured |
| 502 | the socket proxy or Kubernetes does not permit the call, or AdGuard failed or cannot be reached |
| 503 | Docker or the Kubernetes API cannot be reached, or did not answer in time; then an action may still complete |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CONTROL_API_TOKEN` | (required) | at least 32 printable ASCII characters, no spaces |
| `SERVICES_FILE` | `/config/services.yaml` | the registry |
| `BIND_HOST` | `127.0.0.1` (image: `0.0.0.0`) | listen address |
| `BIND_PORT` | `9700` | listen port |
| `DOCKER_HOST` | Docker's default socket | set to the proxy by `docker-compose.yml` |
| `KUBECONFIG` | see [Kubernetes](#kubernetes) | only for `kind: k8s` |
| `ADGUARD_URL`, `ADGUARD_USERNAME`, `ADGUARD_PASSWORD` | (off) | set all three or none |
| `PROMETHEUS_URL` | (off) | Prometheus that scrapes a node exporter |
| `PROMETHEUS_INSTANCE` | (none) | `instance` label to use; needed when several node exporters are scraped |
| `PROMETHEUS_DISK_MOUNT` | `/` | `mountpoint` label for `disk_data` |
| `POWER_URL` | (off) | URL that returns JSON with a number `watts` |

`docker-compose.yml` reads four more: `DOCKER_GID`, `CONTROLLED_CONTAINERS`, `PUBLISH_ADDRESS` (default `127.0.0.1`)
and `COMPOSE_CONTROL_VERSION` (tag of the image it builds or pulls, default `latest`). It sets `BIND_HOST`, `BIND_PORT`,
`SERVICES_FILE` and `DOCKER_HOST` itself; if port 9700 is taken on the host, change the first 9700 under `ports` there.
`CONTROLLED_CONTAINERS` is a regular expression: separate names with `|` and write a dot as `[.]`.

In `.env`, put a value that contains `$`, `#` or a space in single quotes. Compose would change or shorten it otherwise.

### Registry fields

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | the name in the URL: lower-case letters, digits and `-`, unique |
| `kind` | yes | `docker` or `k8s` |
| `ref` | yes | exact container name (not an ID), or `namespace/deployment` |
| `label` | no | display name, default `name` |
| `group` | no | for grouping in a client, default `other` |

## Kubernetes

Use `kind: k8s` and `ref: namespace/deployment`. Outside the image you also need the optional package:
`pip install '.[kubernetes]'` in a checkout. Docker-only use never imports it.

Inside a pod, the pod's service account is used. Otherwise, or if `KUBECONFIG` is set, a kubeconfig is used. With the
compose example, mount the kubeconfig read-only, make it readable for user 10001 and set `KUBECONFIG` to its path in the
container. A kubeconfig that calls a login program (`exec`) does not work in the image.

[deploy/kubernetes/rbac.yaml](deploy/kubernetes/rbac.yaml) has the permissions it needs, for one Deployment `web` in
the namespace `apps`; change both to yours and repeat the Role and RoleBinding for each namespace.

| Action | What happens |
|---|---|
| restart | same change as `kubectl rollout restart`; refused with 409 while the rollout is paused |
| stop | scales to 0 and stores the replica count in the annotation `compose-control/replicas-before-stop` |
| start | scales back to the stored count, or to 1 if there is none |
| restart while stopped | starts it, as Docker does |
| stop or start twice | the second call changes nothing and succeeds |
| logs | last lines of the 10 newest pods, merged by time; with several pods each line shows the pod name |

Actions return when Kubernetes has accepted the change. Watch `state` and `health` for the result.

A HorizontalPodAutoscaler with a minimum above 0 leaves a Deployment alone while it is at 0 replicas, and takes over
again after `start`. A GitOps controller that manages `replicas` may undo a stop.

## Security model

Anyone with the token can stop every service in the registry and read its logs. Treat it like a password.

- **Keep the port private.** The compose file publishes on `127.0.0.1`. To reach it from elsewhere, set
  `PUBLISH_ADDRESS` to a VPN address or put a TLS reverse proxy in front. The API itself speaks plain HTTP. Ports
  published by Docker are usually not filtered by host firewalls such as UFW.
- **The API has no Docker socket.** It reaches Docker through
  [wollomatic/socket-proxy](https://github.com/wollomatic/socket-proxy), which allows `inspect`, `logs`, `start`, `stop`
  and `restart` for the containers in `CONTROLLED_CONTAINERS` and `GET /version`. It cannot list, create, exec into or
  copy files from containers. `inspect` does contain environment variables, so someone who takes over the API process
  could read those of the listed containers. The API never returns them.
- **Kubernetes RBAC has a limit.** Restart needs `patch` on the Deployment, and `patch` can also change its image. Treat
  the service account as able to run code in the namespaces you bind it to, and only list the Deployments you need.
- **The token is checked before the request body is read**, in constant time. Request heads are cut off at about 64 KiB
  and bodies at 16 KiB, and a connection with more than 16 requests waiting for an answer is closed.
- **No documentation pages are served**, and no schema: see [docs/design.md](docs/design.md#openapi).
- The containers run as a non-root user with a read-only file system, no capabilities and `no-new-privileges`.

There is no rate limit and no protection against many slow connections; that is another reason to keep the port
private. Reporting a problem: [SECURITY.md](SECURITY.md).

## Limitations

- Kubernetes: Deployments only, one cluster, no StatefulSets, DaemonSets or Jobs.
- Docker: one host. A Compose project is controlled container by container.
- `overview` shows one machine.
- Registry changes need a restart of compose-control.
- Running it inside a cluster with a service account is covered by unit tests only. The integration test in CI runs it
  outside the cluster with that account's token.

## Development

You need [uv](https://docs.astral.sh/uv/).

```sh
uv sync --all-extras
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest                 # fakes only: no Docker, cluster or network needed
uv run python -m compose_control.openapi > docs/openapi.json    # after an API change
```

CI has two more jobs: one starts the compose example with a real Docker daemon, the other runs the Kubernetes adapter in
a [kind](https://kind.sigs.k8s.io/) cluster.

## AI authorship

Claude (Anthropic) wrote most of this code, its tests and its documentation. It is extracted from a private project
that the author designed and runs. The Kubernetes adapter is new: that project controls Docker only, so the adapter has
automated tests but has not been used in daily operation. Read the code before you give it access to your services.

## License

[MIT](LICENSE) © 2026 Yuwoii
