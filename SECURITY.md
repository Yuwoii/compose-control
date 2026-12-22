# Security policy

## Reporting a vulnerability

Please do not open a public issue. Report it through GitHub's private advisories:
<https://github.com/Yuwoii/compose-control/security/advisories/new>

Say what you found, how to reproduce it and what an attacker could do with it. Fixes are made on `main`.

## Scope

In scope, for example:

- a request without the token that does anything except `GET /healthz`
- an action on a container or Deployment that is not in the registry
- a request through the socket proxy of the compose example that its rules should refuse
- the token, the AdGuard Home password or container environment variables in an answer or a log line
- a client without the token that uses up memory or blocks the server with little traffic

Out of scope, because the README documents it: what a holder of the token can do, many slow connections, plain HTTP on
the published port, and what `patch` on a Deployment allows.
