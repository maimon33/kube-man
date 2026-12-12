#!/usr/bin/env bash
# Runs on the server, from /opt/kubeman, started over SSM by scripts/remote.sh.
# Pulls the images for IMAGE_TAG from ECR, restarts the stack, waits until it is
# healthy (including gateway routing) and rolls back to the previous tag on failure.
set -euo pipefail
cd "$(dirname "$0")"

: "${ECR_REGISTRY:?ECR_REGISTRY is required}"
: "${IMAGE_TAG:?IMAGE_TAG is required}"
: "${AWS_REGION:=eu-central-1}"

# SSM runs commands without HOME; compose.yaml interpolates it.
export HOME="${HOME:-/root}"
# Kubeconfig and AWS config for the terminal (see compose.prod.yml). Deliberately
# not root's ~/.aws: put only what operators should get here.
install -d -m 0700 kube aws

compose() { docker compose -f compose.yaml -f compose.prod.yml "$@"; }
export ECR_REGISTRY
# Recreate the gateway whenever its config changes (see compose.yaml).
KUBEMAN_GATEWAY_CONFIG_SHA="$(sha256sum docker/Caddyfile | cut -c1-16)"
export KUBEMAN_GATEWAY_CONFIG_SHA

# Without its Caddyfile the gateway silently serves Caddy's welcome page.
[ -f docker/Caddyfile ] || { echo "✗ docker/Caddyfile is missing" >&2; exit 1; }

PORT="$(grep -E '^KUBEMAN_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2 || true)"
PORT="${PORT:-3080}"
PREVIOUS_TAG="$(cat .deployed-tag 2>/dev/null || true)"

echo "→ Authenticating with ECR..."
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$ECR_REGISTRY" >/dev/null

start() {
  export IMAGE_TAG="$1"
  echo "→ Pulling images for $IMAGE_TAG..."
  compose pull --quiet
  echo "→ Starting stack..."
  compose up -d --no-build --remove-orphans
}

healthy() {
  for name in kubeman kubeman-bootstrap kubeman-shell kubeman-aws; do
    [ "$(docker inspect -f '{{.State.Health.Status}}' "$name" 2>/dev/null)" = "healthy" ] || return 1
  done
  [ "$(docker inspect -f '{{.State.Running}}' kubeman-gateway 2>/dev/null)" = "true" ] || return 1
  # /status is answered by the identity service through the gateway, so this
  # also proves the Caddyfile is loaded (a redirect is fine behind HTTPS).
  curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/status" | grep -qE '^[23]'
}

wait_healthy() {
  for i in $(seq 1 60); do
    if healthy; then echo "✓ KubeMan healthy"; return 0; fi
    printf '[%2d/60]\r' "$i"
    sleep 2
  done
  return 1
}

start "$IMAGE_TAG"
if wait_healthy; then
  echo "$IMAGE_TAG" > .deployed-tag
  compose ps
  docker image prune -f >/dev/null || true
  exit 0
fi

echo "✗ Health check failed" >&2
compose ps >&2 || true
compose logs --no-color --tail 50 >&2 || true
if [ -n "$PREVIOUS_TAG" ] && [ "$PREVIOUS_TAG" != "$IMAGE_TAG" ]; then
  echo "→ Rolling back to $PREVIOUS_TAG..." >&2
  start "$PREVIOUS_TAG" && wait_healthy || echo "✗ Rollback also failed; manual intervention required" >&2
fi
exit 1
