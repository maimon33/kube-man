#!/usr/bin/env bash
# Deploy KubeMan to the platform host and inspect it, over SSM. Used by
# .github/workflows/deploy.yml and meant to be run by hand the same way:
#
#   AWS_PROFILE=maimon scripts/remote.sh deploy [IMAGE_TAG]   # default: HEAD
#   AWS_PROFILE=maimon scripts/remote.sh status
#   AWS_PROFILE=maimon scripts/remote.sh logs [SERVICE] [LINES]
#   AWS_PROFILE=maimon scripts/remote.sh run 'docker ps'
#
# IMAGE_TAG is a full commit SHA whose images CI pushed to ECR (web-<sha>,
# shell-<sha>). Deployment files for a tag are kept at
# s3://maimons-infra/kubeman/releases/<sha>/, so any tag can be redeployed with
# the files it was built with. Every SSM command prints its ID and console link.
set -euo pipefail
cd "$(dirname "$0")/.."

AWS_REGION="${AWS_REGION:-eu-central-1}"
INSTANCE_NAME="${INSTANCE_NAME:-maimons-infra-host}"
S3_PREFIX="${S3_PREFIX:-s3://maimons-infra/kubeman}"
DEPLOY_PATH=/opt/kubeman
DEPLOY_FILES="compose.yaml compose.prod.yml deploy.sh docker/Caddyfile"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"

die() { echo "ERROR: $*" >&2; exit 1; }

instance_id() {
  if [ -n "${INSTANCE_ID:-}" ]; then echo "$INSTANCE_ID"; return; fi
  local id
  id=$(aws ec2 describe-instances \
    --filters "Name=tag:Name,Values=$INSTANCE_NAME" "Name=instance-state-name,Values=running" \
    --query 'Reservations[0].Instances[0].InstanceId' --output text)
  [ -n "$id" ] && [ "$id" != "None" ] || die "no running instance named $INSTANCE_NAME"
  echo "$id"
}

# run_remote COMMENT TIMEOUT_SECONDS SCRIPT
# Runs SCRIPT with /bin/sh on the host, waits, prints its combined output and
# returns non-zero unless the command succeeded.
run_remote() {
  local comment="$1" timeout="$2" script="$3" iid cid status deadline
  iid=$(instance_id)
  cid=$(aws ssm send-command \
    --instance-ids "$iid" \
    --document-name AWS-RunShellScript \
    --comment "$comment" \
    --parameters "$(jq -n --arg c "exec 2>&1
$script" --arg t "$timeout" '{commands: [$c], executionTimeout: [$t]}')" \
    --query Command.CommandId --output text)
  echo "SSM command $cid on $iid"
  echo "  https://$AWS_REGION.console.aws.amazon.com/systems-manager/run-command/$cid?region=$AWS_REGION"

  deadline=$(( $(date +%s) + timeout + 60 ))
  status=Pending
  while [ "$(date +%s)" -lt "$deadline" ]; do
    status=$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$iid" \
      --query Status --output text 2>/dev/null || echo Pending)
    case "$status" in Pending|InProgress|Delayed) sleep 3 ;; *) break ;; esac
  done

  echo "----- output -----"
  aws ssm get-command-invocation --command-id "$cid" --instance-id "$iid" \
    --query StandardOutputContent --output text || true
  echo "----- $status -----"
  [ "$status" = Success ]
}

# Makes sure the deployment files for TAG are in S3 and prints their prefix.
publish_files() {
  local tag="$1" dest="$S3_PREFIX/releases/$1" f
  if aws s3 ls "$dest/deploy.sh" >/dev/null 2>&1; then
    echo "→ Using deployment files already in $dest" >&2
  elif [ "$(git rev-parse HEAD)" = "$tag" ] && git diff --quiet HEAD -- $DEPLOY_FILES; then
    echo "→ Uploading deployment files to $dest" >&2
    for f in $DEPLOY_FILES; do
      aws s3 cp --only-show-errors "$f" "$dest/$f"
    done
  else
    die "no deployment files in $dest; check out $tag (clean) and rerun to upload them"
  fi
  echo "$dest"
}

cmd_deploy() {
  local tag="${1:-$(git rev-parse HEAD)}" account registry src
  [[ "$tag" =~ ^[0-9a-f]{40}$ ]] || die "IMAGE_TAG must be a full commit SHA, got '$tag'"
  account=$(aws sts get-caller-identity --query Account --output text)
  registry="$account.dkr.ecr.$AWS_REGION.amazonaws.com"

  echo "→ Checking images for $tag in ECR"
  aws ecr describe-images --repository-name kubeman \
    --image-ids "imageTag=web-$tag" "imageTag=shell-$tag" >/dev/null \
    || die "images web-$tag / shell-$tag not found in ECR (did the build job run?)"

  src=$(publish_files "$tag")

  run_remote "kubeman deploy $tag" 900 "set -eu
install -d -m 0755 $DEPLOY_PATH
cd $DEPLOY_PATH
# Docker creates an empty directory when a bind-mount source is missing; it
# would block the real Caddyfile from being written.
if [ -d docker/Caddyfile ]; then rmdir docker/Caddyfile; fi
rm -f deploy-ssm.sh Caddyfile  # leftovers of an earlier deploy method
echo '→ Fetching deployment files from $src'
aws s3 cp --recursive --only-show-errors '$src/' .
ECR_REGISTRY='$registry' IMAGE_TAG='$tag' AWS_REGION='$AWS_REGION' bash deploy.sh"
}

cmd_status() {
  run_remote "kubeman status" 60 "cd $DEPLOY_PATH
echo \"deployed tag: \$(cat .deployed-tag 2>/dev/null || echo none)\"
docker ps -a --filter label=com.docker.compose.project=kubeman \
  --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}\t{{.Image}}'
PORT=\$(grep -E '^KUBEMAN_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2)
echo \"gateway /status on :\${PORT:-3080}: \$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:\${PORT:-3080}/status)\""
}

cmd_logs() {
  local service="${1:-}" lines="${2:-100}"
  [[ "$lines" =~ ^[0-9]+$ ]] || die "LINES must be a number"
  [[ "$service" =~ ^[a-z-]*$ ]] || die "invalid service name '$service'"
  run_remote "kubeman logs $service" 60 "cd $DEPLOY_PATH
IMAGE_TAG=\$(cat .deployed-tag) ECR_REGISTRY=unused \
  docker compose -f compose.yaml -f compose.prod.yml logs --no-color --tail $lines $service"
}

case "${1:-}" in
  deploy) shift; cmd_deploy "$@" ;;
  status) cmd_status ;;
  logs)   shift; cmd_logs "$@" ;;
  run)    shift; [ $# -gt 0 ] || die "usage: $0 run 'COMMAND'"; run_remote "kubeman run" 300 "$*" ;;
  *) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
