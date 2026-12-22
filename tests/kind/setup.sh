#!/usr/bin/env bash
# Prepares the current kubectl context (a disposable kind cluster) for test_kind.py and writes a kubeconfig that has
# only the permissions of deploy/kubernetes/rbac.yaml.
# Usage: tests/kind/setup.sh <kubeconfig to write>
set -euo pipefail
out=$(realpath -m "${1:?usage: setup.sh <kubeconfig to write>}")
cd "$(dirname "$0")/../.."

context=$(kubectl config current-context)
case "$context" in
  kind-*) ;;
  *) echo "current context is $context, not a kind cluster" >&2; exit 1 ;;
esac

kubectl apply -f tests/kind/sample.yaml
# The test also needs a name that RBAC allows and that does not exist.
rbac=$(sed 's/resourceNames: \[web\]/resourceNames: [web, missing]/' deploy/kubernetes/rbac.yaml)
grep -q 'resourceNames: \[web, missing\]' <<< "$rbac"
kubectl apply -f - <<< "$rbac"
for name in web unlisted; do kubectl -n apps rollout status "deployment/$name" --timeout=180s; done

(umask 077 && : > "$out")
server=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.server}')
ca=$(mktemp)
kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 -d > "$ca"
token=$(kubectl -n compose-control create token compose-control --duration=1h)
config() { kubectl config --kubeconfig="$out" "$@" > /dev/null; }
config set-cluster kind --server="$server" --certificate-authority="$ca" --embed-certs=true
config set-credentials compose-control --token="$token"
config set-context test --cluster=kind --user=compose-control
config use-context test
echo "wrote $out"
