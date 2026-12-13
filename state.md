# KubeMan — project state

Working log for process and progress. Update it at the end of each work session.
Last updated: 2026-12-12.

## What exists today

| Area | State | Notes |
|---|---|---|
| Console UI (tiles: resources, terminal, flow, events) | **Live** | All four tiles follow the selected cluster connection (since 2026-12-12). |
| Live terminal | Working | ttyd in `kubeman-shell`, non-root, mounted `~/.kube` and `~/.aws` read-only. Now behind the gateway and gated by `terminal:use`. |
| AWS EKS discovery | Working | `kubeman-aws`; results persisted per install (not per user). Gated by `clusters:view` / `credentials:manage`. |
| First-run bootstrap | Fixed for remote use | See "Bootstrap fix" below. |
| Google sign-in | Working | Redirect URI derived from public URL. Needs HTTPS off localhost. |
| Users, roles, permissions | **New base** | SQLite in the identity service. See below. |
| Audit log | Basic | Identity events only (sign-in, user/role changes). No cluster actions yet. |
| Tenant separation | Not started (by request) | See "Extension points". |
| Kubeconfig per cluster ("Get kubeconfig") | **New, working** | `docker/kubeman_connections.py` in `kubeman-aws`. Profile or pasted creds + optional role, IAM `get-token` auth, one context per connection in `~/.kubeman/managed-kubeconfig`. |
| SSM / SSH tunnels | **New, working** | Supervised in `kubeman-aws` (`ssh -L` / `aws ssm start-session` + relay on 17001+). Kubeconfig uses `tls-server-name`. |
| Storage & persistence panel, stat cards | UI mock | "2.4 GB", "90 days", "1,284 events" are placeholders. |

## Deployment

See `docs/deployment.md`. CI builds images to ECR; `scripts/remote.sh deploy <sha>` (CI or
by hand) ships per-SHA deployment files via S3 and runs `deploy.sh` on the host over SSM.
`scripts/remote.sh status|logs|run` are the debugging entry points.

2026-12-12: **public now.** The tunnel's 3003 was still served by the legacy
`platform-kubeman` (old web-only build, so "Bootstrap service is unavailable"). Stopped it,
moved the gateway to 3003 (`KUBEMAN_PORT=3003`), set `KUBEMAN_PUBLIC_URL`. Setup page and
redirect URI verified through Cloudflare Access. Still to do: drop `platform-kubeman` from
`maimons-infra`; `kubeman-data` volume was created by the old `maimons-platform` project.

2026-09-27: found the gateway running Caddy's default config (the old SSM wrapper `sed`-deleted
the Caddyfile mount and Docker had left an empty `docker/Caddyfile` directory), while the
health check no longer covered the gateway. Both fixed. (The legacy routing noted then was fixed on 2026-12-12, above.)

## Architecture

```
browser ──► kubeman-gateway (Caddy, the only published port)
              /                → kubeman          (Next/vinext web app)
              /status /session /initialize /logout /auth/* /api/*
                               → kubeman-bootstrap (identity service, Python + SQLite)
              /_km/shell/*     → kubeman-shell     (ttyd)       ┐ forward_auth to identity:
              /_km/aws/*       → kubeman-aws       (discovery)  ┘ /auth/check?permission=…
```

- The identity service is still named `kubeman-bootstrap` (container, volume, file
  `docker/bootstrap-api.py`) to avoid breaking existing installs. It now owns
  identity: init, Google OAuth, sessions, users, roles, audit.
- State lives in the `kubeman-bootstrap-data` volume: `system.json` (init config),
  `google-client-secret`, `identity.db` (users, roles, sessions, audit).
- `db/schema.ts` + `drizzle/` (Cloudflare D1) are template leftovers and **not used**
  by the Docker deployment. Decide whether to delete them or migrate identity there.
- `app/chatgpt-auth.ts` is unused template residue (no longer imported).

## Bootstrap fix (remote server)

Root causes found by reading the code (not by reproducing on your server, so if
the failure you saw differs, send me the browser console error and
`docker compose logs`):

1. The browser called `:7681`, `:7682`, `:7683` directly, and compose bound all of
   them to `127.0.0.1`. From a remote browser every call failed, so setup showed
   "Bootstrap service is unavailable".
2. CORS origins were hardcoded to `http://localhost:3080`.
3. OAuth redirect URI and post-login redirects were hardcoded to `localhost`/`:7683`.
4. The terminal and AWS ports had **no authentication**. Anyone who could reach
   them got a shell with the mounted kubeconfig.

Fix: a single-origin gateway; identity derives its public URL from
`KUBEMAN_PUBLIC_URL` or forwarded headers; CORS removed; shell and AWS routes
require a valid session and permission; CSRF header + Origin check on mutations;
`Secure` cookies when served over HTTPS; sign-in failures now show a message.

Verified locally (Docker Desktop): all services healthy; unauthenticated
shell/AWS requests return 401; viewer gets 403 on shell and discovery; ttyd
websocket upgrades through the gateway with a session; identity issues https
redirect URIs behind a TLS proxy; UI (console, admin, invite) exercised in Chrome.
**Not verified:** a real Google sign-in round trip, Caddy's automatic HTTPS
(`KUBEMAN_SITE_ADDRESS`), and a real remote host.

**Breaking change:** the Google redirect URI is now
`<public url>/auth/google/callback` (was `http://localhost:7683/…`). Add the new
URI to the Google OAuth client. The shared "public KubeMan Google app" only
works if `http://localhost:3080/auth/google/callback` is registered on it. Existing
sessions are dropped once on upgrade.

## Users and permissions (base)

- Permission catalog: `PERMISSIONS` in `docker/bootstrap-api.py` (12 permissions
  across clusters, Kubernetes, terminal, administration).
- Built-in roles (re-seeded each start, read-only): `admin`, `operator`, `viewer`.
  Custom roles: create/edit/delete in Admin → Roles & permissions.
- One role per user. The initial administrator is the protected owner. The last
  user able to manage users cannot be disabled, demoted or removed.
- Invite = pre-register an email; the person signs in with Google. No email is sent.
  Allowed domain (set at init) auto-creates unknown users as Viewers.
- Enforcement points today: gateway (shell, AWS), identity API, UI tile visibility.
  `resources:view/manage` and `events:view` only gate UI tiles because those tiles
  are still mock. When real Kubernetes APIs are added they must check these server-side.
- Tests: `python3 -m unittest discover -s tests -p "test_*.py"` (RBAC, last-admin
  safety, CSRF, disabled-user revocation, audit).

### Known gaps / caution

- `terminal:use` is effectively "whatever the mounted kubeconfig and AWS profile can
  do". Permissions such as `resources:manage` do **not** constrain the shell. Treat
  it as an admin-grade permission until per-user kube credentials exist.
- The AWS cluster list is shared by all users (no per-user or per-tenant scoping).
- No login rate limiting beyond the setup code; no session list / "sign out everywhere".
- Admin UI has no editing of the allowed domain or Google settings after init
  (`settings:manage` exists but nothing uses it yet).
- `npm test` is broken: `tests/rendered-html.test.mjs` is the old starter-template test.
- Pre-existing lint errors (`react-hooks/set-state-in-effect`) in `ConsoleApp.tsx` and
  `BootstrapGate.tsx`; `tsc` errors only in `db/` and `worker/` (Cloudflare types).

## Extension points for tenant separation (not started)

- Add a `tenants` table and a `tenant_id` on users, roles (or a role-binding table
  `user_id, role_id, scope_type, scope_id` replacing `users.role_id`).
- `/auth/check` already receives the user; extend it with scope (cluster/namespace)
  and have the gateway pass the target.
- AWS discovery store and audit events need a tenant column.
- Terminal needs per-user/tenant kubeconfig homes (currently one shared `operator` home).

## Next steps (proposed order)

1. Confirm the remote deployment works on your server (HTTPS choice, redirect URI).
2. Real Kubernetes API layer (server-side, uses per-request identity + permission
   checks) to replace mock resource/event data.
3. Per-user impersonation or scoped kubeconfigs, so `resources:*` really constrains actions.
4. Audit every cluster action (exec, delete, scale, edit) through the same audit log.
5. Tenant separation (design above).
6. Feature backlog below; monitoring/alerting/Slack detail in `docs/FUTURE_FEATURES.md`.

## Feature ideas from other Kubernetes UIs

Compared from knowledge of Kubernetes Dashboard, Headlamp, Lens/OpenLens, Rancher,
Portainer, Aptakube, k9s and Argo CD (not re-checked against their current releases).
KubeMan's differentiators already: multi-pane tiles, AWS/EKS infrastructure view,
real shell, Google-identity RBAC.

**Baseline every k8s GUI has (KubeMan lacks these; highest value):**
- Real resource browser for all kinds, incl. CRDs: list, filter, sort, namespace picker, labels/annotations.
- Resource detail with YAML view/edit + diff before apply, and related objects (owner refs, pods of a Deployment).
- Pod logs: live stream, multi-container, previous instance, search, download, multi-pod tail by selector.
- Exec into a container and port-forward from the browser.
- Events per resource and cluster-wide, with warning filtering.
- Actions: scale, restart rollout, rollback, delete, cordon/drain nodes, edit resources.
- Global search / command palette across clusters and resources (the ⌘K button is a stub).
- Metrics: CPU/memory per pod/node (metrics-server), with charts.

**Where Headlamp / Lens / Rancher go further:**
- Headlamp: plugin system, map/graph view of resources, OIDC login with RBAC-aware UI
  (hides what the user's own Kubernetes RBAC forbids), per-cluster settings. Worth copying: **use the user's own
  identity against the API server via impersonation** so Kubernetes RBAC and KubeMan RBAC agree.
- Lens: multi-cluster catalog with grouping, built-in terminal per cluster, Helm chart
  browser/install, node shell, extensions.
- Rancher: teams/projects with tenant-scoped RBAC (matches your upcoming tenant work),
  cluster provisioning, app catalog, fleet-wide policy.
- Portainer: deployment from Git/manifests/templates, registry credentials, per-environment access.
- Aptakube: fast multi-cluster view, side-by-side cluster comparison, offline-friendly.
- k9s: keyboard-driven navigation, pulse dashboard, "xray" dependency view, saved aliases.
- Argo CD: application-centric health/sync status, drift detection, rollback history.

**Suggested additions specific to KubeMan (grouped):**

*Operations*
- Helm releases: list, values, history, diff, rollback, install from repo.
- Workload health inbox: crash loops, pending pods, failed probes, image-pull errors, with one-click "explain".
- Node view: capacity, pressure conditions, taints, pods per node, drain with confirmation.
- Cost/right-sizing hints from requests vs usage.
- Manifest apply from Git URL or paste, with server-side dry-run and diff.
- Secrets handling: masked by default, reveal requires a dedicated permission and is audited.

*Platform / admin*
- Approval workflow for risky actions (delete, scale to zero, prod exec) with two-person rule.
- Time-boxed access (temporary elevation) and break-glass roles.
- Session management: active sessions, sign out everywhere, idle timeout.
- Audit export (CSV/JSON, webhook/SIEM), retention setting, tamper-evident chain.
- Additional identity providers (Microsoft Entra, Okta/generic OIDC), SSO group → role mapping, optional SCIM.
- Email invitation delivery, and API tokens for automation.
- Cluster onboarding beyond EKS: GKE, AKS, kubeconfig upload, in-cluster agent for private clusters (removes the bastion problem).

*Experience*
- Saved views and shareable deep links to a resource/log/namespace (the schema already has `saved_views`).
- Compare two clusters/namespaces (config drift).
- Dark mode and keyboard shortcuts; per-user default cluster/namespace.
- Notifications center tied to the alert/Slack plan in `docs/FUTURE_FEATURES.md`.

## Decisions to make

- Where should durable app data live long term: keep SQLite in the identity service,
  or move to a shared database (Postgres) before adding tenants and cluster inventory?
- Impersonation (Kubernetes RBAC as source of truth) vs KubeMan-only RBAC vs both.
- Is the shell a normal feature or an admin/break-glass feature?
- Rename `kubeman-bootstrap` to `kubeman-identity` (needs a volume migration).

## Cluster connections (2026-12-12)

- Before: discovery only listed clusters; nothing produced a kubeconfig. The cluster
  picker passed EKS cluster *names* to the shell, which never matched the ARN-named
  contexts, so switching cluster silently kept the default context. Pasted keys were
  discarded, so kubectl could not use them. The tunnel modal saved nothing.
- Now: `POST /_km/aws/connections` validates the identity (`sts get-caller-identity`,
  optional `assume-role`) and `eks describe-cluster`, then writes the record
  (`connections.json`, no secrets), secrets (`secrets/`, 0600), the managed kubeconfig
  and (re)starts the tunnel. `GET` lists with live tunnel status; `/test` runs
  `kubectl get --raw /version`; `/delete` removes everything. Gateway: list/test need
  `clusters:view`; writes need `clusters:manage` + `credentials:manage`. POSTs to
  `kubeman-aws` now require the `X-KubeMan-Request` header (CSRF from sibling
  subdomains; the session cookie is SameSite=Lax).
- The shell exports `KUBECONFIG=<copy of ~/.kube/config>:<managed-kubeconfig>`.
  Managed cluster/user entries are named `kubeman/<context>` so they can't be shadowed.
- `session-manager-plugin` is built from source for Alpine in `Dockerfile.shell`
  (pinned 1.2.896.0). `kubeman-aws` prod memory 128m → 384m (each SSM tunnel keeps an
  `aws` CLI process alive).
- Tests: `tests/test_connections.py` (fake AWS CLI in `tests/fixtures/`). End-to-end
  tests run real tunnels (SSM via a fake plugin, SSH via a real `sshd`) to a TLS API
  stand-in through the Kubernetes Python client; they skip without `openssl`, the
  `kubernetes` package, or root for `sshd`.
- **Not verified:** the Docker image build (Docker Hub was unreachable from the work
  environment, so the Go stage for session-manager-plugin and the Caddyfile
  `expression` matchers were not run), real AWS SSM/EKS, and real kubectl (the Python
  client stood in). Check with `docker compose build` and `caddy validate`.
- Open: keys are stored in plain files (owner-only) — a secret broker/KMS would be
  better; contexts are shared by all users like the rest of the shell home.

## Phone layout (2026-12-12)

- ≤760px: one tile at a time with a bottom tile bar (hidden tiles stay mounted, so the
  shell survives switching); a ☰ menu replaces the top-bar actions; admin is a normal
  scrolling page; dialogs are bottom sheets; inputs are 16px (no iOS zoom); the shell is
  sized to `visualViewport` so the keyboard shrinks it instead of covering it.
- Touch terminal (any coarse pointer): command field + Run, suggestion chips (recent
  commands first), keys phones lack (Esc, Tab, ^C/^D/^L/^R, arrows, | ~ - /), A−/A+ font
  (saved per device; phones default to 11px), ⌨ to type directly into xterm (vim, less).
  It writes into ttyd's `window.term` in the same-origin iframe (`input()` on xterm ≥ 5.4,
  else the internal `triggerDataEvent`) — check this if ttyd is upgraded.
- vinext ignores `viewportFit`/`interactiveWidget`; ConsoleApp appends them to the meta tag.
- Verified in headless Chrome at 390×844 (touch) against a real ttyd + identity service;
  desktop layout unchanged. Not tested on a physical iPhone/Android yet.

## Gateway config reload, SSM instance picker (2026-12-12)

- Bug: after deploying `a9b07b8`, `/_km/aws/connections` returned 404. `deploy.sh` replaces
  `docker/Caddyfile` (new file), but the running gateway keeps the old config: Caddy reads it
  once, its admin API is off, and compose saw no change to recreate it. Now `deploy.sh`
  exports the Caddyfile hash and compose passes it to the gateway as an environment
  variable, so a config change recreates the gateway.
- SSM tunnels: "Running instances" picker (`POST /_km/aws/connections/instances`, same
  permissions as creating a connection) lists running EC2 with Name tag, IP, AZ, VPC and SSM
  agent status; cluster-VPC + SSM-online first. Saving a connection pins its instance as the
  bastion for that account/region/VPC (`~/.kubeman/bastions.json`); it is listed first and
  preselected next time. Needs `ec2:DescribeInstances`; `ssm:DescribeInstanceInformation`
  is optional (status shows "unknown" without it).

## Live tiles and connection diagnostics (2026-12-12)

- Kubernetes / Resource flow / Events tiles read the selected connection's cluster:
  `GET /_km/k8s/overview|events?context=&namespace=` (gateway: `resources:view` /
  `events:view`) → `docker/kubeman_k8s.py` in kubeman-aws → one `kubectl get
  namespaces,nodes,pods,replicasets,deployments,statefulsets,daemonsets,services,ingresses
  -o json` (+ metrics-server if present) through the managed kubeconfig, so the same IAM
  identity and tunnel as the terminal. Cached 5 s per (context, namespace); the UI polls
  every 15 s (overview) / 10 s (events, pausable) only while the page is visible.
  Namespace choice is remembered per context on the device. Clusters without a
  kubeconfig show a "Get kubeconfig" prompt instead of sample data (mock data removed).
- Flow = Ingress → Service → workload, from ingress backends and service selectors
  matched to pod owners (ReplicaSet → Deployment). Capped at 60 boxes when not filtered.
- Test (Admin → Cluster connections) now runs steps and shows them: Tunnel → Network (TLS
  handshake through the tunnel, verifying the EKS certificate) → Authentication (`/version`)
  → Permissions (`auth can-i list pods -A`). It names the likely cause: bastion cannot
  reach the endpoint (security group / VPC DNS), private endpoint without a tunnel,
  missing EKS access entry.
- Terminal: on start it prints which context it uses and whether that context's tunnel
  port (kubeman-aws:<port>) is reachable from the shell container.

## Saved AWS credentials and clearer failures (2026-12-12)

- **AWS credentials** (Admin): named sets of keys (`~/.kubeman/credentials.json` metadata,
  keys in `secrets/aws-credentials` as profile `kubeman-cred-<id>`). Connections, SSM
  tunnels, instance listing and discovery pick a set; "Paste new" replaces the keys once and
  restarts the tunnels that use it. Per-connection pasted keys still work for older connections.
  API: `GET/POST /_km/aws/credentials`, `/credentials/check`, `/credentials/delete`
  (list: `clusters:view`; changes: `credentials:manage`).
- AWS reports no remaining lifetime for temporary keys. Exact expiry is read from pasted
  JSON with `Expiration`; otherwise a "Valid for" choice gives an estimate (~). Shown as
  "pasted 2h ago · ~expires in 1h", warning in the last 15 min.
- Expired keys look like a plain 401 to the API server (`eks get-token` only presigns), so on
  401 / credential errors the service asks STS (`get-caller-identity`, cached 30 s) and
  answers with `code: credentials_expired|credentials_invalid|unauthorized|tunnel_down|
  unreachable|timeout`. Tiles show the cause with the fix (Paste new credentials / Open
  cluster connections) and keep the last data under a red banner; refresh spins while
  loading and shows "updated/failed Xs ago". A workspace-bar chip flags the selected
  connection's expired credentials.

## Workload details, smarter flow, terminal tools (2026-12-13)

- `docker/kubeman_k8s.py`: `detail` (insights from container states, events, template
  config; revisions, HPA, IRSA), `logs`, `manifest` (YAML; kinds allow-listed, never
  Secret), `act` (restart / scale 0–100 / rollback / delete pod / run CronJob; logged to
  `actions.jsonl` with the user from the gateway's `X-KubeMan-User`), `history`. Overview
  adds `insights`. Routes: `GET /_km/k8s/{overview,flow,detail,logs,manifest}`
  (`resources:view`), `/events` (`events:view`), `POST /_km/k8s/action`
  (`resources:manage`; the gateway strips any client-sent user header).
- `docker/kubeman_flow.py` (pure): flow graph by direction (all / inbound / outbound),
  workloads by pod-template selectors (scaled-to-zero still connect), LB / Ingress entries,
  PVCs (EBS/EFS from the provisioner), dependencies from env / ConfigMaps / ExternalName,
  service-to-service calls, HPA / IRSA / secret-ref badges, issues per node, system
  namespaces hidden by default, 150-node cap (problems first).
- Terminal: `write_terminal_aws` writes `~/.kubeman/aws-config` (mounted config + a
  role profile per connection with a role) and `terminal-aws.json`; the context shell
  exports `AWS_PROFILE/AWS_REGION/AWS_CONFIG_FILE/AWS_SHARED_CREDENTIALS_FILE`.
- UI: `app/ClusterViews.tsx` (insights strip, workloads table, detail panel, flow view,
  terminal command lists), `app/clusterData.ts` (polling hook), renew-credentials popup.

## Nodes, YAML editing, AWS dependency checks, audit archive (2026-12-13)

- `docker/kubeman_nodes.py`: `nodes` (inventory + requests/limits from pod specs,
  metrics-server node usage, kubelet `stats/summary` for up to 40 nodes in parallel,
  network rates from the previous sample only), `node_detail`, `node_action`
  (cordon/uncordon/drain --ignore-daemonsets --delete-emptydir-data --timeout=150s).
- `docker/kubeman_edit.py` (PyYAML, `py3-yaml` in the image): cleaned YAML, review via
  `kubectl replace --dry-run=server`, apply via `kubectl replace` (resourceVersion guard),
  versions in `~/.kubeman/versions/<context>/<ns>/<kind>/<name>/`, restore.
- `docker/kubeman_awsdeps.py`: per-dependency Describe calls in the cluster's
  account/region (ARN / URL / host decide), VPC compared with the cluster's, cached 2 min.
- Audit: identity service owns the store (`audit_events` + source/outcome/cluster/ip,
  `settings` table); `POST /internal/audit` (private network only: refused when forwarded
  or without `X-KubeMan-Internal`; the gateway 404s `/internal/*`), `GET /api/audit`
  (filters, paging), `/api/audit/export`, `/api/audit/stats`, `GET/PATCH
  /api/settings/audit` (`settings:manage`), hourly retention pruning that keeps unshipped
  events. `docker/kubeman_audit.py` in kubeman-aws queues events (outbox file if the
  identity service is down) and ships to S3 (`aws s3 cp -`, SSE-S3). The gateway now
  passes `X-KubeMan-User` (from the auth check only) on every write route.
- UI: `app/NodesView.tsx` (Nodes tile, node panel), `app/AuditAdmin.tsx` (audit list,
  settings), YAML editor and versions in the detail panel, dependency badges in the flow,
  five-tile layout. The fake "storage" admin section was removed.

## Session log

- 2026-12-13 — Nodes tile; YAML edit/review/apply with versions; AWS dependency checks; full audit log with retention and S3 archive.

- 2026-12-13 — Workload detail panel with actions and logs; inbound/outbound flow with AWS dependencies and PVCs; terminal tool tabs and AWS identity; renew-credentials popup.

- 2026-12-12 — Saved AWS credential sets; expiry estimate; clear expired/unauthorized/tunnel errors in tiles.
- 2026-12-12 — Live Kubernetes/Flow/Events tiles; step-by-step connection test; terminal tunnel check.
- 2026-12-12 — Gateway recreated on config change (fixes connections 404); SSM instance picker with pinned bastion.
- 2026-12-12 — Phone layout and touch terminal mode.
- 2026-12-12 — Cluster connections: kubeconfig get (profile / pasted creds / role), SSM and
  SSH tunnels, admin UI, gateway routes, tests. Fixed terminal cluster switching for EKS.
- 2026-09-22 — Added deploy workflow (ECR build + SSH deploy), modeled on mosar's
  build-and-push; SSH replaces its SSM step. Not yet run.
- 2026-09-22 — Diagnosed and fixed remote bootstrap (gateway, public URL, auth on shell/AWS);
  added users/roles/permissions base, audit log, admin UI, tests, README, this file.
