# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The project will use
[Semantic Versioning](https://semver.org/) from its first release.

## [Unreleased]

### Added

- HTTP API with one bearer token: status, restart, start, stop and logs for the services in a fixed registry
- Docker adapter that uses exact container names
- Kubernetes adapter for Deployments: a stop scales to 0 and remembers the replica count, logs of several pods are merged
- example RBAC manifest with the permissions the Kubernetes adapter needs
- compose example with a socket proxy that allows only the needed calls for the listed containers
- optional: AdGuard Home protection, statistics and cache flush
- optional: memory, disk and power figures in `/api/overview`
- token check before the request body is read, and limits on the size of request head and body and on pipelined requests
- check of the whole configuration at start
- OpenAPI schema in `docs/openapi.json`
