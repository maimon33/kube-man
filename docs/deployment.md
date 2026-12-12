# Deployment

KubeMan runs on the platform host (EC2 instance tagged `Name=maimons-infra-host`,
eu-central-1) under `/opt/kubeman`. There is no SSH: everything goes through SSM.

## How a deploy works

1. **CI** (`.github/workflows/deploy.yml`, on push to `main`): runs the identity
   tests, builds both images and pushes them to ECR `kubeman` as `web-<sha>` and
   `shell-<sha>`.
2. **`scripts/remote.sh deploy <sha>`** (the CI deploy job, or you):
   - checks both images exist in ECR,
   - uploads `compose.yaml`, `compose.prod.yml`, `deploy.sh`, `docker/Caddyfile`
     to `s3://maimons-infra/kubeman/releases/<sha>/` (reused if already there),
   - sends one SSM command that copies those files into `/opt/kubeman` and runs
     `deploy.sh`.
3. **`deploy.sh`** (on the host, as root): logs in to ECR with the instance role,
   pulls, `compose up`, waits until the four app containers are healthy **and**
   `GET /status` through the gateway returns 2xx/3xx. On success it writes
   `.deployed-tag`; on failure it prints `compose ps` and logs and rolls back to
   the previous tag.

Server-only files, never overwritten: `.env`, `.deployed-tag`, `kube/`, `aws/`.

## Commands

Run from the repo root with an AWS profile that can use SSM (locally: `maimon`).

```bash
export AWS_PROFILE=maimon
scripts/remote.sh status                  # deployed tag, containers, gateway /status
scripts/remote.sh logs                    # last 100 lines of every service
scripts/remote.sh logs kubeman-gateway 50 # one service
scripts/remote.sh run 'docker ps -a'      # any command on the host
scripts/remote.sh deploy                  # deploy HEAD (images must be built by CI)
scripts/remote.sh deploy <sha>            # redeploy an older build
```

From GitHub: **Actions → Build, push to ECR and deploy → Run workflow**, with
`image_tag` set to redeploy an existing build without rebuilding.

Every command prints its SSM command ID and a console link. Output is stdout and
stderr combined. SSM keeps only the last ~24 KB; if it is cut off, open the link.

## Debugging checklist

| Symptom | Look at |
|---|---|
| Deploy fails "images not found in ECR" | The build job for that SHA failed or has not finished. |
| Deploy fails "no deployment files in S3" | Redeploying a SHA built before `releases/` existed: check it out and run `deploy` once. |
| Health check fails | The printed `compose ps` / logs; then `logs <service>`. |
| Gateway shows "Caddy works!" | `docker/Caddyfile` did not reach the host. `deploy.sh` now refuses to start without it. |
| Site shows the old console | Cloudflare tunnel routing, see below. |

## Public routing

`kubeman.maimons.dev` goes through the Cloudflare tunnel on the host
(`cloudflared tunnel --config /etc/cloudflared/config.yml run`) to
`127.0.0.1:3003`. Since 2026-12-12 that port belongs to `kubeman-gateway`:
`/opt/kubeman/.env` sets `KUBEMAN_PORT=3003` and `KUBEMAN_PUBLIC_URL=https://kubeman.maimons.dev`.
The site is also behind Cloudflare Access (email code), in front of KubeMan's own Google sign-in.

The legacy container `platform-kubeman` (web only, `kubeman:amd64-latest`, from
`/opt/platform/compose.yaml`, started by `maimons-infra/platform/deploy-services.sh`)
is stopped with restart disabled. **Remove it from that compose file and script**, or
the next platform deploy will try to bind 3003 again. Symptom when the wrong
container answers: "Bootstrap service is unavailable" and `/status` returns a plain
`Not Found` without the gateway's `X-Content-Type-Options` header.

## Permissions this relies on

- GitHub OIDC role `maimons-infra-github-ssm`: ECR push, `ec2:DescribeInstances`,
  `ssm:SendCommand`, `ssm:GetCommandInvocation`, `s3:PutObject` on
  `maimons-infra/kubeman/*`.
- Instance role `maimons-infra-host`: `AmazonSSMManagedInstanceCore`, ECR pull on
  `kubeman`, `s3:GetObject`/`ListBucket` on `maimons-infra`.
