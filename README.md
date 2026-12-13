# KubeMan Console

KubeMan is a multi-pane Kubernetes operations console for resources, shell commands,
traffic flow, events, saved views, and workspace administration.

## Run on macOS with Docker Desktop

1. Open Docker Desktop and wait until it reports that the engine is running.
2. Open Terminal in this project folder.
3. Start KubeMan:

   ```bash
   docker compose up --build -d
   ```

4. Open [http://localhost:3080](http://localhost:3080).

On the first launch, KubeMan opens the secure initialization page. Retrieve the
one-time startup code with:

```bash
docker compose logs kubeman-bootstrap
```

Enter the code, configure a Google OAuth web application, and set the first
administrator email. The setup page shows the exact **authorized redirect URI**
to register in Google Cloud. It is the address you open KubeMan with plus
`/auth/google/callback`, for example:

```text
http://localhost:3080/auth/google/callback
```

To offer the public Google application created for the KubeMan open-source
project during setup, copy `.env.example` to `.env` and provide its two Google
OAuth values before starting Docker. That application only works where its
redirect URI is registered with Google. The app is used only to pass a verified
email identity to KubeMan for user matching and authentication. The
startup code is deleted after initialization. Google secrets and system state
remain in the dedicated `kubeman-bootstrap-data` volume and are not written to source files.

### Running on a remote server

KubeMan is served through one gateway container (`kubeman-gateway`); the web app,
identity service, terminal and AWS discovery stay on a private Docker network.
The gateway is the only published port and it also enforces sign-in and
permissions for the terminal and AWS routes.

1. Copy `.env.example` to `.env` and set `KUBEMAN_BIND=0.0.0.0`.
2. Serve KubeMan over **HTTPS**. Google only accepts `https` redirect URIs
   (except for localhost). Either put your own TLS proxy/load balancer in front
   of `KUBEMAN_PORT` and set `KUBEMAN_PUBLIC_URL=https://your.domain`, or let the
   gateway obtain a certificate: set `KUBEMAN_SITE_ADDRESS=your.domain`,
   `KUBEMAN_PORT=80`, `KUBEMAN_HTTPS_PORT=443` and open both ports.
3. `docker compose up --build -d`, read the startup code from the bootstrap
   logs, open your URL and complete setup. Register the redirect URI shown on
   the setup page in Google Cloud.

The default deployment does not expose any port beyond loopback, so an SSH tunnel
(`ssh -L 3080:localhost:3080 server`) also works without HTTPS.

### Users, roles and permissions

The initial administrator is the system owner. From **Admin → Users & access**
they can invite people by Google email, assign a role, disable or remove them.
Built-in roles are Administrator, Operator and Viewer; custom roles pick exactly
which permissions apply (see `PERMISSIONS` in `docker/bootstrap-api.py`).
Permissions are checked on every request, so changes take effect immediately.
Setting an allowed email domain during setup auto-creates unknown users from
that domain as Viewers. Sign-ins and membership changes are recorded in the audit log.

The container restarts automatically after Docker Desktop restarts. The named
`kubeman-data` volume is retained when the container is replaced.

The terminal pane is a real non-root Bash shell in the companion
`kubeman-shell` container. Its home directory and command history persist in the
`kubeman-shell-home` volume. `kubectl`, Helm, AWS CLI, Git, curl, jq/yq, Vim,
Nano, networking tools, and standard Linux utilities are installed. Your Mac's
`~/.kube` and `~/.aws` directories are mounted read-only. The Docker socket and
Mac filesystem are not exposed.

### Cluster connections (kubeconfig and tunnels)

**Admin → Cluster connections → Get kubeconfig** (or **Get kubeconfig** on a
discovered cluster) creates a kubeconfig context for an EKS cluster:

- **Cluster name and region**, an optional **context name** (defaults to the cluster name).
- **AWS identity for IAM authentication:** a mounted AWS profile, or credentials
  pasted into the text box (`export AWS_…` lines from the AWS access portal, a
  credentials-file block, or `aws sts assume-role` JSON), plus an optional role to assume.
  kubectl runs `aws eks get-token` with this identity on every token refresh, so pasted
  keys are kept in an owner-only file (`~/.kubeman/secrets/aws-credentials` in the
  shell-home volume). Temporary keys stop working when they expire: edit the
  connection and paste fresh ones.
- **Reach the API endpoint:** direct, **SSM** (instance ID; port forwarding to the
  endpoint through Session Manager) or **SSH** (host or IP, user, port, unencrypted
  private key; the host key is pinned on first connect). Tunnels run in
  `kubeman-aws`, reconnect on their own, and the kubeconfig points at them with
  `tls-server-name` set to the EKS endpoint so its certificate still validates.

The terminal sees these contexts next to the mounted `~/.kube/config`; picking one
in the cluster selector switches the terminal to it. **Test** calls `/version`
through the same kubeconfig. Creating or changing connections needs both
`clusters:manage` and `credentials:manage`. If the mounted `~/.kube/config` has a
context with the same name, the connection's context wins in the terminal.

**Kubeconfig** on a connection shows the generated entry (server, `tls-server-name`,
the `aws eks get-token` exec). It does not change between calls: kubectl asks for a
fresh token (about 15 minutes) on every run. Endpoint and CA only change if the
cluster is recreated or its certificate rotated; **Re-read from AWS** picks that up.

The IAM identity still needs access inside the cluster (an EKS access entry or an
`aws-auth` mapping). **Access** on a connection shows who it signs in as (an
assumed-role session is mapped through its role), whether the cluster reads access
entries or only `aws-auth`, and what is granted now. It can create the access entry
and associate an EKS access policy (View by default), as the connection itself or as
saved admin credentials (needs `eks:CreateAccessEntry` and
`eks:AssociateAccessPolicy`), and it prints the `aws` commands and the `aws-auth`
snippet for doing it by hand. Beyond that, and for SSM: `ssm:StartSession` on the instance and the
`AWS-StartPortForwardingSessionToRemoteHost` document, an SSM agent on the
instance, and a route from it to the endpoint on 443.

### Workloads, flow and the terminal

- **Kubernetes tile**: a "needs attention" list (crash loops, OOM kills, pending pods,
  unready workloads, not-ready nodes), then workloads or pods. Click any row for the
  detail panel: insights, facts (IRSA role, volumes, autoscaler), containers with last exit
  reasons and limits, pods, revisions, conditions, logs (live, previous run, filter,
  download), events, YAML and the history of actions taken from KubeMan.
- **Actions** (role permission `resources:manage`): rolling restart, scale, roll back a
  Deployment to a revision, delete a pod, run a CronJob now. Each attempt is logged with
  the signed-in user in `~/.kubeman/actions.jsonl` and shown under History. The cluster
  identity needs write access for these (for example `AmazonEKSEditPolicy`).
- **Resource flow**: *Inbound* (ingress / load balancer → service → workload), *Outbound*
  (workload → in-cluster services it calls, AWS services and external APIs it uses, PVCs),
  or both. Dependencies are read from environment variables, ConfigMaps a workload loads
  (env, envFrom, mounted) and ExternalName services: RDS/Aurora, ElastiCache, MemoryDB,
  DocumentDB, SQS, SNS, DynamoDB, S3, OpenSearch, MSK, Kinesis, Lambda, Secrets Manager,
  and other `https://` hosts. Secret values are never read; secret references are counted.
  Namespace chips, a "system namespaces" toggle, search and "problems only" narrow it;
  click a box to trace its path, double-click for details.
- **Terminal**: the kubectl / helm / aws tabs offer ready-made commands for the selected
  cluster and namespace. `aws` in the terminal acts as the connection (same saved keys,
  profile and role as kubectl), with `$KUBEMAN_EKS_CLUSTER` set.
- **Nodes tile**: every node with what manages it (managed node group, Karpenter
  pool, Auto Mode, Fargate), instance type, zone, spot/on-demand and EC2 instance; CPU,
  memory and pod slots as used (metrics-server or kubelet) against requested and
  allocatable; disk, image disk, network rates and PIDs from the kubelet stats summary
  (needs `nodes/proxy`); conditions, taints and issues (pressure, nearly full, kubelet
  version skew). Live only, refreshed every 15 s. The node panel lists its pods with
  requests and usage, events, labels and images, and can cordon, uncordon and drain
  (DaemonSet pods stay; PodDisruptionBudgets are respected).
- **YAML editing** (`resources:manage`): Edit → Review (server-side dry run, diff
  against live) → Apply (`kubectl replace`, refused if the object changed meanwhile).
  The previous state is kept as a version (last 25 per object) and can be restored.
- **AWS dependencies** in the flow are looked up with the connection's identity, only in
  the cluster's own account and region: status and key numbers (RDS/Aurora, ElastiCache,
  SQS depth and DLQ, DynamoDB, S3 region, OpenSearch, MSK, Lambda, Secrets Manager
  metadata, ...), and whether they sit in the cluster's VPC. Anything elsewhere is shown
  as "not checked". Read-only describe calls; secret values and messages are never read.
- **Audit log** (Administration): sign-ins, member and role changes, every cluster
  change (with YAML diffs), connection, access and credential changes and settings, with
  who, cluster, outcome and source IP. Search, filter, expand, export CSV / JSONL.
  Retention (days, or forever) prunes hourly; the optional **S3 archive** uploads new
  events as encrypted JSON-lines objects on an interval, with saved credentials or the
  server's identity, and pruning never drops events that haven't reached S3.
- When saved AWS keys expire or are rejected, a small "Renew credentials" card pops up
  on the workspace: paste new keys there and every tunnel and view using them recovers.

To use a different port, run `KUBEMAN_PORT=8080 docker compose up --build -d`
(the redirect URI changes with it).

### Stop or restart

```bash
docker compose stop
docker compose start
```

### Remove the container

```bash
docker compose down
```

The data volume remains after `docker compose down`. To deliberately remove it too,
run `docker compose down --volumes`.

### View logs

```bash
docker compose logs -f kubeman kubeman-gateway kubeman-bootstrap
```

## Local development without Docker

Requires Node.js 22.13 or newer. The app expects the gateway and services from
`compose.yaml` on the same origin, so for a working sign-in run the compose stack;
`npm run dev` alone only serves the UI shell.

```bash
npm ci
npm run dev
```

The current build is the web-console and control-plane foundation. Connecting real
clusters, executing shell commands, and storing credentials requires the isolated
cluster-agent and secret-broker services.

See [Future features](docs/FUTURE_FEATURES.md) for the monitoring, alerting, and
Slack integration roadmap.

## Tests

```bash
python3 -m unittest discover -s tests -p "test_*.py"   # identity service and RBAC
```

Project status and roadmap: [state.md](state.md).
