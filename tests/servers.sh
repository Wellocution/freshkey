#!/usr/bin/env bash
# Runs a command (default: the real-server tests) with throwaway servers up on loopback ports: a Vault dev server,
# Loki, moto (Secrets Manager, S3, SSM) and, when kind is available, a kind cluster. Exports the FRESHKEY_IT_*
# variables the tests read and removes every server on exit. PostgreSQL needs nothing here: the local_pg fixture
# starts its own container. kind comes from $KIND, else PATH, else a checksum-verified download of a pinned release
# into $FRESHKEY_IT_CACHE (default: ~/.cache/freshkey-it); FRESHKEY_IT_NO_KIND=1 skips the cluster.
#
#   tests/servers.sh                              the server suite
#   tests/servers.sh uv run pytest -q tests/x.py  any command, with the variables set
set -euo pipefail

VAULT_IMAGE="hashicorp/vault:2.2.2@sha256:dfa48c2fa2b0099ccb47681ec5c4804bf5aec9d6879ecfee07ad4b92a5427ad6"
LOKI_IMAGE="grafana/loki:3.7.10@sha256:b43c257ccfc925d4a50b8717cac61a3b51df8c48d01847936057e5c4075a24a7"
MOTO_IMAGE="motoserver/moto:5.2.5@sha256:59a1965d845249b04def37a0e2565f9cc6c44543cb89b68e90f28f344b3b0d1a"
KIND_VERSION="v0.33.0"

kind_sha256() {
  case "$1" in
    darwin-arm64) echo 0c8c7dbe5e23594a198b786c4bc13dacc101fa6196b0cb0b23a1ca44e61f4b4f ;;
    darwin-amd64) echo 5a99f26f57246dc9319dd294803313197a0f34d33c525b3ea8b655db5916ece0 ;;
    linux-amd64) echo aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d ;;
    linux-arm64) echo 20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2 ;;
  esac
}

here="$(cd "$(dirname "$0")/.." && pwd)"
run_id="freshkey-it-$(openssl rand -hex 4)"
work="$(mktemp -d)"
cluster=""
kind=""

cleanup() {
  if [ -n "$cluster" ]; then "$kind" delete cluster --name "$cluster" >/dev/null 2>&1 || true; fi
  docker ps --all --quiet --filter "name=^$run_id-" | xargs docker rm --force >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

port_of() {
  docker port "$1" "$2/tcp" | head -n 1 | sed 's/.*://'
}

start() {
  local name="$run_id-$1" port="$2"
  shift 2
  docker run --detach --rm --name "$name" --publish "127.0.0.1::$port" "$@" >/dev/null
  port_of "$name" "$port"
}

wait_for() {
  local what="$1" url="$2"
  for _ in $(seq 1 120); do
    if curl --silent --fail --output /dev/null "$url"; then return 0; fi
    sleep 0.5
  done
  echo "servers.sh: $what did not come up at $url" >&2
  exit 1
}

kind_binary() {
  if [ -n "${KIND:-}" ]; then echo "$KIND"; return; fi
  if command -v kind >/dev/null; then command -v kind; return; fi
  local platform
  platform="$(uname -s | tr '[:upper:]' '[:lower:]')-$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')"
  local expected
  expected="$(kind_sha256 "$platform")"
  if [ -z "$expected" ]; then return; fi
  local cache="${FRESHKEY_IT_CACHE:-$HOME/.cache/freshkey-it}"
  local binary="$cache/kind-$KIND_VERSION-$platform"
  if [ ! -x "$binary" ]; then
    mkdir -p "$cache"
    curl --silent --fail --location --output "$binary.download" \
      "https://github.com/kubernetes-sigs/kind/releases/download/$KIND_VERSION/kind-$platform"
    if [ "$(shasum -a 256 "$binary.download" | cut -d ' ' -f 1)" != "$expected" ]; then
      rm -f "$binary.download"
      echo "servers.sh: kind $KIND_VERSION for $platform does not match its pinned sha256" >&2
      exit 1
    fi
    chmod +x "$binary.download"
    mv "$binary.download" "$binary"
  fi
  echo "$binary"
}

vault_token="$(openssl rand -hex 16)"
vault_port="$(start vault 8200 --cap-add IPC_LOCK --env "VAULT_DEV_ROOT_TOKEN_ID=$vault_token" "$VAULT_IMAGE")"
loki_port="$(start loki 3100 "$LOKI_IMAGE")"
moto_port="$(start moto 5000 "$MOTO_IMAGE")"

export FRESHKEY_IT_VAULT_ADDR="http://127.0.0.1:$vault_port"
export FRESHKEY_IT_VAULT_TOKEN="$vault_token"
export FRESHKEY_IT_LOKI_URL="http://127.0.0.1:$loki_port"
export FRESHKEY_IT_AWS_ENDPOINT="http://127.0.0.1:$moto_port"
export FRESHKEY_IT_AWS_SERVER=moto
wait_for Vault "$FRESHKEY_IT_VAULT_ADDR/v1/sys/health"
wait_for Loki "$FRESHKEY_IT_LOKI_URL/ready"
wait_for moto "$FRESHKEY_IT_AWS_ENDPOINT/moto-api/"

if [ "${FRESHKEY_IT_NO_KIND:-}" != 1 ]; then
  kind="$(kind_binary)"
  if [ -n "$kind" ]; then
    cluster="$run_id"
    export FRESHKEY_IT_KUBECONFIG="$work/kubeconfig"
    "$kind" create cluster --name "$cluster" --kubeconfig "$FRESHKEY_IT_KUBECONFIG" --wait 120s >&2
  else
    echo "servers.sh: no kind for this platform; the Kubernetes server tests skip" >&2
  fi
fi

cd "$here"
if [ "$#" -eq 0 ]; then
  set -- uv run --frozen --all-extras python -m pytest -q tests/test_servers.py tests/test_vault_kv2_store.py \
    tests/test_aws_secrets_manager_store.py tests/test_remote_journals.py
fi
"$@"
