#!/usr/bin/env bash
# Starts the compose example with a real Docker daemon and controls a demo container through it. For a disposable CI
# machine: it writes .env and services.yaml, refuses to run where they exist, and leaves them and the containers there.
set -euo pipefail
cd "$(dirname "$0")/../.."

for file in .env services.yaml; do
  if [ -e "$file" ]; then echo "$file exists, not overwriting it" >&2; exit 1; fi
done

show_logs() { docker compose logs; }
trap show_logs ERR

token=$(openssl rand -hex 32)
{
  echo "CONTROL_API_TOKEN=$token"
  echo "DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)"
  echo "CONTROLLED_CONTAINERS=demo-listed"
} > .env
echo '- { name: demo, kind: docker, ref: demo-listed }' > services.yaml
chmod 644 services.yaml

docker compose -f tests/compose/demo.yml up -d
docker compose up -d --build --wait

url=http://127.0.0.1:9700/api/services
api() { curl -fsS --max-time 40 -H "Authorization: Bearer $token" "$@"; }
state() { api "$url/demo" | jq -r .state; }
expect() { # what, expected, actual
  if [ "$2" != "$3" ]; then echo "FAIL $1: expected '$2', got '$3'" >&2; return 1; fi
  echo "ok   $1"
}

expect "no token" 401 "$(curl -s -o /dev/null -w '%{http_code}' "$url")"
expect "status" running "$(state)"
sleep 2
logs=$(api "$url/demo/logs?tail=1" | jq -r .logs)
expect "logs" tick "$(echo "$logs" | cut -d ' ' -f 2)"
api -X POST "$url/demo/stop" > /dev/null
expect "state after stop" exited "$(state)"
expect "stopped in Docker" exited "$(docker inspect -f '{{.State.Status}}' demo-listed)"
api -X POST "$url/demo/stop" > /dev/null
expect "state after a second stop" exited "$(state)"
api -X POST "$url/demo/start" > /dev/null
expect "state after start" running "$(state)"
before=$(docker inspect -f '{{.State.StartedAt}}' demo-listed)
api -X POST "$url/demo/restart" > /dev/null
expect "state after restart" running "$(state)"
after=$(docker inspect -f '{{.State.StartedAt}}' demo-listed)
expect "start time changed" yes "$([ "$before" != "$after" ] && echo yes || echo no)"

# Straight to the proxy, from the only container it accepts. The first two calls show that a refusal is not just a
# broken connection.
proxy() { # method, path
  docker compose exec -T compose-control python -c '
import http.client, sys
connection = http.client.HTTPConnection("socket-proxy", 2375, timeout=10)
connection.request(sys.argv[1], sys.argv[2])
print(connection.getresponse().status)' "$1" "$2"
}
v=/v$(docker version -f '{{.Server.APIVersion}}')
expect "proxy: version" 200 "$(proxy GET /version)"
expect "proxy: inspect a listed container" 200 "$(proxy GET "$v/containers/demo-listed/json")"
expect "proxy: list" 403 "$(proxy GET "$v/containers/json")"
expect "proxy: archive" 403 "$(proxy GET "$v/containers/demo-listed/archive?path=/etc/passwd")"
expect "proxy: inspect another container" 403 "$(proxy GET "$v/containers/demo-unlisted/json")"
expect "proxy: stop another container" 403 "$(proxy POST "$v/containers/demo-unlisted/stop")"
expect "proxy: exec" 403 "$(proxy POST "$v/containers/demo-listed/exec")"
expect "the other container still runs" running "$(docker inspect -f '{{.State.Status}}' demo-unlisted)"
echo "all checks passed"
