"use client";

import { type CSSProperties, type DragEvent as ReactDragEvent, type FormEvent, type PointerEvent as ReactPointerEvent, type RefObject, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { ADMIN_PERMISSIONS, type User, api, can } from "./api";
import { ago, useClusterData } from "./clusterData";
import { DetailPanel, FlowView, InsightsStrip, KIND_SHORT, type ObjectRef, type OverviewInsight, WorkloadsTable, terminalCommands } from "./ClusterViews";
import { InviteModal, RolesPanel, UsersPanel, useAccess } from "./AccessAdmin";
import { NodePanel, NodesView } from "./NodesView";
import { AuditPanel, AuditSettings, useAuditStats } from "./AuditAdmin";

type ModalType = "credential" | "connection" | "credset" | "kubeconfig" | "access";
/** A saved set of AWS keys (docker/kubeman_connections.py: save_credset). Never contains the keys. */
type Credset = {
  id: string; name: string; accessKeyTail: string; temporary: boolean; expiresAt: string; expiresEstimated?: boolean;
  accountId: string; identityArn: string; updatedAt: string; checkedAt: string;
  status: "ok" | "expired" | "invalid" | "error" | "unknown"; message: string; usedBy: string[];
};
type PaneId = "resources" | "terminal" | "flow" | "nodes" | "events";
type AwsCredentialInput = { profile: string; region: string; roleArn: string; credentials: string; credentialId: string };
type TunnelMode = "none" | "ssm" | "ssh";
type TunnelStatus = { state: "starting" | "connecting" | "up" | "down" | "error" | "stopped" | "unknown"; message?: string; since?: string; restarts?: number; credentials?: string };
/** One kubeconfig context managed by KubeMan (see docker/kubeman_connections.py). */
type ClusterConnection = {
  context: string; clusterName: string; region: string; auth: "profile" | "keys" | "credentials"; profile: string; roleArn: string;
  tunnel: { mode: TunnelMode; target?: string; targetName?: string; host?: string; user?: string; sshPort?: number; port?: number };
  endpoint: string; status: string; version: string; endpointPublicAccess: boolean; endpointPrivateAccess: boolean;
  identityArn: string; accountId: string; updatedAt: string; tunnelStatus?: TunnelStatus;
  credentialId?: string; credentialName?: string; credentialStatus?: Credset["status"];
};
/** Prefill for the connection form: a discovered cluster, or an existing connection to edit. */
type ConnectionDraft = { clusterName?: string; region?: string; existing?: ClusterConnection };
type ConnectionInput = {
  clusterName: string; region: string; context: string; profile: string; credentials: string; credentialId: string; roleArn: string;
  tunnel: { mode: TunnelMode; target?: string; targetName?: string; host?: string; user?: string; sshPort?: string; privateKey?: string };
};
/** A running EC2 instance offered as the SSM hop (see list_instances in kubeman_connections.py). */
type Ec2Instance = {
  instanceId: string; name: string; privateIp: string; availabilityZone: string; instanceType: string; vpcId: string;
  inClusterVpc: boolean; ssm: "online" | "offline" | "none" | "unknown"; pinned: boolean;
};
/** Live cluster views (docker/kubeman_k8s.py). */
type PodRow = { name: string; namespace: string; createdAt: string; phase: string; status: string; ready: string; restarts: number; node: string; ownerKind: string; owner: string; healthy: boolean; cpuMillis: number | null; memoryBytes: number | null };
type WorkloadRow = { kind: string; name: string; namespace: string; createdAt: string; desired: number; ready: number; healthy: boolean };
type ServiceRow = { name: string; namespace: string; createdAt: string; type: string; clusterIP: string; ports: string[]; external: string[] };
type IngressRow = { name: string; namespace: string; createdAt: string; hosts: string[]; backends: string[]; address: string; className: string };
type ClusterOverview = {
  context: string; namespace: string; fetchedAt: string; namespaces: string[]; nodes: { total: number; ready: number };
  summary: { pods: number; podsHealthy: number; workloads: number; workloadsHealthy: number; services: number; ingresses: number };
  pods: PodRow[]; podsTruncated: boolean; workloads: WorkloadRow[]; services: ServiceRow[]; ingresses: IngressRow[];
  metrics: boolean; insights: OverviewInsight[]; insightTotal: number; warnings: string[];
};
type ClusterEvent = { type: string; reason: string; message: string; kind: string; name: string; namespace: string; count: number; time: string };
type ClusterEvents = { events: ClusterEvent[]; total: number; warnings: number; fetchedAt: string; errors: string[] };
type TestStep = { step: string; ok: boolean; detail: string; required: boolean };
type TestResult = { ok: boolean; error: string; version: string; steps: TestStep[]; running?: boolean };
type InstanceList = { instances: Ec2Instance[]; vpcId: string; pinned: string; ssmStatusKnown: boolean; clusterError: string };
type AwsCluster = {
  name: string; region: string; status: string; version: string; platformVersion: string;
  endpoint: string; endpointIps: string[]; assignedRoleArn: string; assignedRoleName: string;
  clusterServiceRoleArn: string; accountId: string; endpointPublicAccess: boolean;
  endpointPrivateAccess: boolean; publicAccessCidrs: string[]; discoveredAt: string;
  vpc: { VpcId?: string; CidrBlock?: string; IsDefault?: boolean };
  subnets: { SubnetId?: string; AvailabilityZone?: string; CidrBlock?: string; AvailableIpAddressCount?: number; MapPublicIpOnLaunch?: boolean }[];
  securityGroups: { GroupId?: string; GroupName?: string; Description?: string; VpcId?: string }[];
  networkConfig: { ipFamily?: string; serviceIpv4Cidr?: string; serviceIpv6Cidr?: string };
};

const tileCatalog: { id: PaneId; name: string; description: string; icon: string; permission: string }[] = [
  { id: "resources", name: "Kubernetes resources", description: "Workloads, services, and health", icon: "K8", permission: "resources:view" },
  { id: "terminal", name: "Live terminal", description: "Bash, kubectl, Helm, and AWS", icon: ">_", permission: "terminal:use" },
  { id: "flow", name: "Resource flow", description: "Topology and live traffic paths", icon: "⌘", permission: "resources:view" },
  { id: "nodes", name: "Nodes", description: "Capacity, live usage and health per node", icon: "▦", permission: "resources:view" },
  { id: "events", name: "Events & history", description: "Warnings, changes, and audit trail", icon: "◷", permission: "events:view" },
];

const credentials = [
  ["production-eks", "AWS IAM role", "1234 5678 9012", "Healthy", "Aug 2, 2026"],
  ["staging-eks", "Access key", "2345 6789 0123", "Rotate soon", "May 18, 2026"],
  ["billing-readonly", "AWS IAM role", "1234 5678 9012", "Healthy", "Jul 29, 2026"],
];

const exampleCluster = "production-us-east-1";

const MOBILE_TILE_LABELS: Record<PaneId, string> = { resources: "Resources", terminal: "Terminal", flow: "Flow", nodes: "Nodes", events: "Events" };

export default function ConsoleApp({ user }: { user: User }) {
  const [section, setSection] = useState<"workspace" | "admin">("workspace");
  const [chosenTiles, setVisibleTiles] = useState<PaneId[]>(["resources", "terminal", "flow", "nodes", "events"]);
  // Tiles the signed-in user has no permission for are never shown or loaded.
  const visibleTiles = useMemo(() => chosenTiles.filter((id) => can(user, tileCatalog.find((tile) => tile.id === id)?.permission ?? "")), [chosenTiles, user]);
  const [splitDirection, setSplitDirection] = useState<"vertical" | "horizontal">("vertical");
  const [splitX, setSplitX] = useState(54);
  const [splitY, setSplitY] = useState(50);
  const [collapsed, setCollapsed] = useState<Set<PaneId>>(new Set());
  const [resourceScope, setResourceScope] = useState("Workloads");
  const [eventFilter, setEventFilter] = useState("All");
  const [eventsPaused, setEventsPaused] = useState(false);
  const [dataRevision, setDataRevision] = useState(0);
  // Namespace per cluster context, remembered on this device.
  const [namespaces, setNamespaces] = useState<Record<string, string>>(() => {
    try { return JSON.parse(window.localStorage.getItem("kubeman-namespaces") ?? "{}") as Record<string, string>; } catch { return {}; }
  });
  const [selectedCluster, setSelectedCluster] = useState(exampleCluster);
  const [awsClusters, setAwsClusters] = useState<AwsCluster[]>([]);
  const [connections, setConnections] = useState<ClusterConnection[]>([]);
  const [connectionDraft, setConnectionDraft] = useState<ConnectionDraft>({});
  const [testResults, setTestResults] = useState<Record<string, TestResult>>({});
  const [credsets, setCredsets] = useState<Credset[]>([]);
  const [credsetDraft, setCredsetDraft] = useState<Credset | null>(null);
  const [connectionContext, setConnectionContext] = useState("");
  // The object open in the detail panel, and the terminal's command palette.
  const [detailTarget, setDetailTarget] = useState<ObjectRef | null>(null);
  const [terminalTool, setTerminalTool] = useState("bash");
  const [nodeTarget, setNodeTarget] = useState<string | null>(null);
  // Re-render twice a minute so "updated 40s ago" / "expires in 12m" stay current.
  const [, setClock] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => setClock((tick) => tick + 1), 30000);
    return () => window.clearInterval(timer);
  }, []);
  const [shellBaseUrl, setShellBaseUrl] = useState("");
  const [shellRevision, setShellRevision] = useState(0);
  const [palette, setPalette] = useState("forest");
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [tileMenuOpen, setTileMenuOpen] = useState(false);
  // Phones show one tile at a time, picked from the bottom bar (CSS decides the layout).
  const [mobileTile, setMobileTile] = useState<PaneId>("terminal");
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const terminalFrame = useRef<HTMLIFrameElement>(null);
  const [draggedTile, setDraggedTile] = useState<PaneId | null>(null);
  const [modal, setModal] = useState<ModalType | null>(null);
  // A new object per message restarts the timer, so a newer toast is never cut short by an older one.
  const [toastMessage, setToastMessage] = useState<{ text: string } | null>(null);
  const toast = toastMessage?.text ?? "";
  useEffect(() => {
    if (!toastMessage) return;
    const timer = window.setTimeout(() => setToastMessage(null), toastMessage.text.length > 90 ? 6000 : 2600);
    return () => window.clearTimeout(timer);
  }, [toastMessage]);


  useEffect(() => {
    const savedPalette = window.localStorage.getItem("kubeman-palette");
    if (savedPalette) setPalette(savedPalette);
    const savedTileOrder = window.localStorage.getItem("kubeman-tile-order");
    if (savedTileOrder) {
      try {
        const order = JSON.parse(savedTileOrder) as PaneId[];
        if (order.length && order.every((tile) => tileCatalog.some((item) => item.id === tile))) setVisibleTiles(order);
      } catch { /* Ignore malformed device-local layout preferences. */ }
    }
    if (can(user, "terminal:use")) setShellBaseUrl("/_km/shell/");
    if (can(user, "clusters:view")) {
      // Prefer a cluster with a kubeconfig context; keep any choice already made.
      const choose = (name: string) => setSelectedCluster((current) => current === exampleCluster ? name : current);
      api<{ credentials?: Credset[] }>("/_km/aws/credentials").then((data) => setCredsets(data.credentials ?? [])).catch(() => undefined);
      api<{ connections?: ClusterConnection[] }>("/_km/aws/connections")
        .then((data) => {
          setConnections(data.connections ?? []);
          if (data.connections?.length) choose(data.connections[0].context);
        })
        .catch(() => undefined)
        .finally(() => api<{ clusters?: AwsCluster[] }>("/_km/aws/clusters")
          .then((data) => {
            const discovered = data.clusters ?? [];
            setAwsClusters(discovered);
            if (discovered.length) choose(discovered[0].name);
          })
          .catch(() => undefined));
    }
  }, [user]);

  const refreshConnections = useCallback(async () => {
    const [data, saved] = await Promise.all([
      api<{ connections?: ClusterConnection[] }>("/_km/aws/connections"),
      api<{ credentials?: Credset[] }>("/_km/aws/credentials").catch(() => null),
    ]);
    setConnections(data.connections ?? []);
    if (saved) setCredsets(saved.credentials ?? []);
  }, []);

  // Tunnel status changes on its own (connect, drop, reconnect); poll while it matters.
  const tunnelsSettling = connections.some((item) => item.tunnel.mode !== "none" && item.tunnelStatus?.state !== "up");
  useEffect(() => {
    if (!can(user, "clusters:view") || (section !== "admin" && !tunnelsSettling)) return;
    const timer = window.setInterval(() => { refreshConnections().catch(() => undefined); }, tunnelsSettling ? 3000 : 10000);
    return () => window.clearInterval(timer);
  }, [user, section, tunnelsSettling, refreshConnections]);

  // Track the visible viewport, so the layout shrinks above the on-screen keyboard
  // instead of the keyboard covering the terminal (used by the phone layout only).
  useEffect(() => {
    // Draw under the notch / home bar, and let the keyboard resize the layout (Android).
    const meta = document.querySelector<HTMLMetaElement>('meta[name="viewport"]');
    if (meta && !meta.content.includes("interactive-widget")) meta.content += ", viewport-fit=cover, interactive-widget=resizes-content";
    const viewport = window.visualViewport;
    if (!viewport) return;
    const update = () => {
      document.documentElement.style.setProperty("--app-height", `${Math.round(viewport.height)}px`);
      document.documentElement.style.setProperty("--app-top", `${Math.round(viewport.offsetTop)}px`);
    };
    update();
    viewport.addEventListener("resize", update);
    viewport.addEventListener("scroll", update);
    return () => { viewport.removeEventListener("resize", update); viewport.removeEventListener("scroll", update); };
  }, []);

  // Kubeconfig contexts first, then discovered clusters that have none yet.
  const clusterNames = useMemo(() => {
    const names = [...connections.map((item) => item.context), ...awsClusters.map((cluster) => cluster.name).filter((name) => !connections.some((item) => item.context === name))];
    return names.length ? names : [exampleCluster];
  }, [connections, awsClusters]);
  const selectedConnection = connections.find((item) => item.context === selectedCluster);
  const selectedClusterDetails = awsClusters.find((cluster) => selectedConnection
    ? cluster.name === selectedConnection.clusterName && cluster.region === selectedConnection.region
    : cluster.name === selectedCluster);

  // Live tiles: read the selected cluster through its kubeconfig context (and tunnel).
  const liveContext = selectedConnection?.context ?? "";
  const namespace = liveContext ? namespaces[liveContext] ?? "" : "";
  const query = `context=${encodeURIComponent(liveContext)}&namespace=${encodeURIComponent(namespace)}`;
  const wantOverview = Boolean(liveContext) && can(user, "resources:view") && (visibleTiles.includes("resources") || visibleTiles.includes("flow"));
  const wantEvents = Boolean(liveContext) && can(user, "events:view") && visibleTiles.includes("events");
  const overview = useClusterData<ClusterOverview>(wantOverview ? `/_km/k8s/overview?${query}` : "", 15000, dataRevision);
  const clusterEvents = useClusterData<ClusterEvents>(wantEvents ? `/_km/k8s/events?${query}` : "", eventsPaused ? 0 : 10000, dataRevision);
  const filteredEvents = useMemo(() => (clusterEvents.data?.events ?? []).filter((event) => eventFilter === "All" || event.type === eventFilter), [clusterEvents.data, eventFilter]);

  // A tile found expired/rejected AWS credentials: reload connection status so the
  // workspace bar (and the terminal's user) see it too.
  const liveCode = String(overview.details.code ?? clusterEvents.details.code ?? "");
  useEffect(() => {
    if (!liveCode.startsWith("credentials_")) return;
    const timer = window.setTimeout(() => { refreshConnections().catch(() => undefined); }, 0);
    return () => window.clearTimeout(timer);
  }, [liveCode, refreshConnections]);

  function chooseNamespace(value: string) {
    setNamespaces((current) => {
      const next = { ...current, [liveContext]: value };
      try { window.localStorage.setItem("kubeman-namespaces", JSON.stringify(next)); } catch { /* Storage unavailable. */ }
      return next;
    });
  }

  function downloadEvents() {
    const blob = new Blob([JSON.stringify(clusterEvents.data?.events ?? [], null, 2)], { type: "application/json" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `${liveContext}-${namespace || "all"}-events.json`;
    link.click();
    URL.revokeObjectURL(link.href);
  }

  // Renew-credentials popup: the first broken credential (the selected cluster's first); "Later" hides it for 20 minutes.
  const [snoozed, setSnoozed] = useState<Record<string, number>>({});
  const liveCredentialId = String(overview.details.credentialId ?? clusterEvents.details.credentialId ?? "");
  const renewList = useMemo(() => renewCandidates(credsets, connections, selectedCluster, liveCredentialId), [credsets, connections, selectedCluster, liveCredentialId]);
  const renewTarget = renewList.find((item) => !isSnoozed(snoozed[item.key]));

  const openAccess = (context: string) => { setConnectionContext(context); setModal("access"); };
  const liveFix = { credentials: fixCredentials, admin: () => setSection("admin"), access: () => openAccess(liveContext), canFixCredentials: can(user, "credentials:manage") };
  const credentialAlert = selectedConnection?.auth === "credentials" && selectedConnection.credentialStatus && ["expired", "invalid"].includes(selectedConnection.credentialStatus)
    ? selectedConnection : null;
  const noKubeconfig = <ClusterEmpty cluster={selectedCluster} discovered={selectedClusterDetails} example={!awsClusters.length && !connections.length} canConnect={can(user, "credentials:manage") && can(user, "clusters:manage")} connect={() => openConnection(selectedClusterDetails ? { clusterName: selectedClusterDetails.name, region: selectedClusterDetails.region } : {})} openAdmin={() => setSection("admin")} />;

  const shellUrl = useMemo(() => shellBaseUrl
    ? `${shellBaseUrl}?arg=${encodeURIComponent(selectedCluster)}&r=${shellRevision}`
    : "", [selectedCluster, shellBaseUrl, shellRevision]);

  async function signOut() {
    try { await api("/logout", { method: "POST" }); } catch { /* Session may already be gone. */ }
    window.location.assign("/");
  }

  function notify(message: string) {
    setToastMessage({ text: message });
  }

  /** Type a command into the live terminal (opening the tile if needed); run it or leave it to finish. */
  function runInTerminal(command: string, run: boolean) {
    if (!can(user, "terminal:use")) return;
    if (!visibleTiles.includes("terminal")) addTile("terminal");
    setCollapsed((current) => { const next = new Set(current); next.delete("terminal"); return next; });
    setMobileTile("terminal");
    setDetailTarget(null);
    let attempts = 0;
    const tryType = () => {
      if (typeIntoTerminal(terminalFrame, command + (run ? "\r" : ""))) { terminalIn(terminalFrame)?.focus(); return; }
      if (++attempts < 12) { window.setTimeout(tryType, 500); return; }
      navigator.clipboard?.writeText(command).catch(() => undefined);
      notify("The terminal isn’t ready — the command was copied instead");
    };
    window.setTimeout(tryType, 50);
  }

  function choosePalette(nextPalette: string) {
    setPalette(nextPalette);
    window.localStorage.setItem("kubeman-palette", nextPalette);
    setPaletteOpen(false);
    notify(`${nextPalette[0].toUpperCase()}${nextPalette.slice(1)} palette applied`);
  }

  function togglePane(id: PaneId) {
    setCollapsed((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }

  function addTile(id: PaneId) {
    setVisibleTiles((current) => {
      const next = current.includes(id) ? current : [...current, id];
      window.localStorage.setItem("kubeman-tile-order", JSON.stringify(next));
      return next;
    });
    setCollapsed((current) => {
      const next = new Set(current);
      next.delete(id);
      return next;
    });
    setTileMenuOpen(false);
    notify(`${tileCatalog.find((tile) => tile.id === id)?.name ?? "Tile"} added`);
  }

  function removeTile(id: PaneId) {
    setVisibleTiles((current) => {
      const next = current.filter((tile) => tile !== id);
      window.localStorage.setItem("kubeman-tile-order", JSON.stringify(next));
      return next;
    });
    notify("Tile removed — restore it from Add tile");
  }

  function reorderTile(source: PaneId, target: PaneId) {
    if (source === target) return;
    setVisibleTiles((current) => {
      const from = current.indexOf(source);
      const to = current.indexOf(target);
      if (from < 0 || to < 0) return current;
      const next = [...current];
      next.splice(from, 1);
      next.splice(to, 0, source);
      window.localStorage.setItem("kubeman-tile-order", JSON.stringify(next));
      return next;
    });
    notify(`${tileCatalog.find((tile) => tile.id === source)?.name ?? "Tile"} moved`);
  }

  function moveTile(id: PaneId, change: -1 | 1) {
    const index = visibleTiles.indexOf(id);
    const target = visibleTiles[index + change];
    if (target) reorderTile(id, target);
  }

  function startResize(axis: "x" | "y", event: ReactPointerEvent<HTMLButtonElement>) {
    event.preventDefault();
    const grid = event.currentTarget.parentElement;
    if (!grid) return;
    const rect = grid.getBoundingClientRect();
    document.body.classList.add("is-resizing");
    const move = (pointer: PointerEvent) => {
      const value = axis === "x"
        ? ((pointer.clientX - rect.left) / rect.width) * 100
        : ((pointer.clientY - rect.top) / rect.height) * 100;
      const clamped = Math.max(22, Math.min(78, value));
      if (axis === "x") setSplitX(clamped); else setSplitY(clamped);
    };
    const stop = () => {
      document.body.classList.remove("is-resizing");
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
  }

  async function discoveryDone(input: AwsCredentialInput) {
    const result = await api<{ clusters?: AwsCluster[] }>("/_km/aws/discover", { method: "POST", body: input });
    const discovered = result.clusters ?? [];
    setAwsClusters(discovered);
    if (discovered.length && !connections.length) {
      setSelectedCluster(discovered[0].name);
      setShellRevision((revision) => revision + 1);
    }
    setModal(null);
    notify(discovered.length ? `${discovered.length} EKS cluster${discovered.length === 1 ? "" : "s"} discovered` : "AWS connected — no EKS clusters found in this scope");
  }

  async function connectionDone(input: ConnectionInput & { newCredentials?: { name: string; credentials: string; validForMinutes: number } }) {
    const { newCredentials, ...connection } = input;
    if (newCredentials) {
      // Save the pasted keys as a named set first, then point the connection at it.
      const saved = await api<{ credential: Credset }>("/_km/aws/credentials", { method: "POST", body: newCredentials });
      connection.credentialId = saved.credential.id;
      connection.credentials = "";
    }
    const result = await api<{ connection: ClusterConnection; warnings?: string[] }>("/_km/aws/connections", { method: "POST", body: connection });
    await refreshConnections().catch(() => undefined);
    setModal(null);
    setSelectedCluster(result.connection.context);
    setShellRevision((revision) => revision + 1);
    notify(result.warnings?.[0] ?? `Kubeconfig context ${result.connection.context} ready${result.connection.tunnel.mode === "none" ? "" : ` · ${result.connection.tunnel.mode.toUpperCase()} tunnel starting`}`);
  }

  function openConnection(draft: ConnectionDraft) {
    setConnectionDraft(draft);
    setModal("connection");
  }

  async function removeConnection(item: ClusterConnection) {
    if (!window.confirm(`Remove the kubeconfig context "${item.context}"${item.tunnel.mode === "none" ? "" : " and its tunnel"}? Stored keys for it are deleted.`)) return;
    try {
      await api("/_km/aws/connections/delete", { method: "POST", body: { context: item.context } });
      await refreshConnections();
      notify(`${item.context} removed`);
    } catch (failure) { notify(failure instanceof Error ? failure.message : "Could not remove the connection"); }
  }

  async function testConnection(item: ClusterConnection) {
    setTestResults((current) => ({ ...current, [item.context]: { ok: false, error: "", version: "", steps: [], running: true } }));
    try {
      const result = await api<TestResult>("/_km/aws/connections/test", { method: "POST", body: { context: item.context } });
      setTestResults((current) => ({ ...current, [item.context]: result }));
      notify(result.ok ? `${item.context}: Kubernetes API reachable · ${result.version}` : `${item.context}: ${result.error}`);
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : "Test failed";
      setTestResults((current) => ({ ...current, [item.context]: { ok: false, error: message, version: "", steps: [{ step: "Test", ok: false, detail: message, required: true }] } }));
    }
  }

  function openCredset(credset: Credset | null) {
    setCredsetDraft(credset);
    setModal("credset");
  }

  async function credsetDone(result: { credential: Credset; refreshed: string[] }) {
    await refreshConnections().catch(() => undefined);
    setModal(null);
    setDataRevision((revision) => revision + 1);
    setShellRevision((revision) => revision + (result.refreshed.includes(selectedCluster) ? 1 : 0));
    notify(`Credentials “${result.credential.name}” saved${result.refreshed.length ? ` · ${result.refreshed.join(", ")} refreshed` : ""}`);
  }

  async function checkCredset(credset: Credset) {
    try {
      const result = await api<{ credential: Credset }>("/_km/aws/credentials/check", { method: "POST", body: { id: credset.id } });
      await refreshConnections().catch(() => undefined);
      notify(result.credential.status === "ok" ? `“${credset.name}” works` : `“${credset.name}”: ${result.credential.message || result.credential.status}`);
    } catch (failure) { notify(failure instanceof Error ? failure.message : "Check failed"); }
  }

  async function deleteCredset(credset: Credset) {
    if (!window.confirm(`Delete the saved credentials “${credset.name}”? The keys are removed from KubeMan.`)) return;
    try {
      await api("/_km/aws/credentials/delete", { method: "POST", body: { id: credset.id } });
      await refreshConnections().catch(() => undefined);
      notify(`“${credset.name}” deleted`);
    } catch (failure) { notify(failure instanceof Error ? failure.message : "Delete failed"); }
  }

  const canFixCredentials = can(user, "credentials:manage");
  /** "Paste new credentials" for a failing cluster view or connection. */
  function fixCredentials(credentialId?: string) {
    const credset = credsets.find((item) => item.id === credentialId);
    if (credset && canFixCredentials) openCredset(credset);
    else setSection("admin");
  }

  const modalElement = modal === "credential"
    ? <DiscoveryModal credsets={credsets} close={() => setModal(null)} submit={discoveryDone} />
    : modal === "connection"
      ? <ConnectionModal draft={connectionDraft} clusters={awsClusters} credsets={credsets} close={() => setModal(null)} submit={connectionDone} />
      : modal === "credset"
        ? <CredsetModal existing={credsetDraft} close={() => setModal(null)} saved={credsetDone} />
        : modal === "kubeconfig"
          ? <KubeconfigModal context={connectionContext} canRefresh={can(user, "clusters:manage") && can(user, "credentials:manage")} close={() => setModal(null)} refreshed={(message) => { refreshConnections().catch(() => undefined); setDataRevision((revision) => revision + 1); setShellRevision((revision) => revision + 1); notify(message); }} />
          : modal === "access"
            ? <AccessModal context={connectionContext} credsets={credsets} canGrant={can(user, "clusters:manage") && can(user, "credentials:manage")} close={() => setModal(null)} granted={(message) => { setDataRevision((revision) => revision + 1); notify(message); }} />
            : null;

  if (section === "admin") {
    return (
      <div className="admin-app" data-palette={palette}>
        <AdminHeader signOut={signOut} user={user} palette={palette} paletteOpen={paletteOpen} setPaletteOpen={setPaletteOpen} choosePalette={choosePalette} onBack={() => setSection("workspace")} />
        <AdminView user={user} clusters={awsClusters} connections={connections} onKubeconfig={(context) => { setConnectionContext(context); setModal("kubeconfig"); }} onAccess={openAccess} credsets={credsets} onCredset={openCredset} onCheckCredset={checkCredset} onDeleteCredset={deleteCredset} testResults={testResults} onCredential={() => setModal("credential")} onConnection={openConnection} onRemove={removeConnection} onTest={testConnection} notify={notify} />
        {modalElement}
        {toast && <div className="toast">✓&nbsp;&nbsp;{toast}</div>}
      </div>
    );
  }

  const gridStyle = { "--split-x": `${splitX}%`, "--split-y": `${splitY}%` } as CSSProperties;
  const layout = Math.max(1, visibleTiles.length);
  const activeMobileTile = visibleTiles.includes(mobileTile) ? mobileTile : visibleTiles[0];
  const movementProps = (id: PaneId) => ({
    position: visibleTiles.indexOf(id), total: visibleTiles.length, dragging: draggedTile === id, mobileActive: activeMobileTile === id,
    move: moveTile,
    dragStart: (event: ReactDragEvent<HTMLElement>) => {
      setDraggedTile(id);
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", id);
    },
    dragEnd: () => setDraggedTile(null),
    drop: () => {
      if (draggedTile) reorderTile(draggedTile, id);
      setDraggedTile(null);
    },
  });

  return (
    <div className="app" data-palette={palette}>
      <header className="topbar">
        <div className="brand"><div className="brand-mark">KM</div><span>KubeMan</span></div>
        <label className="cluster-select" aria-label="Current cluster">
          <i className="cluster-dot" />
          <select value={selectedCluster} onChange={(event) => {
            setSelectedCluster(event.target.value);
            setShellRevision((revision) => revision + 1);
            notify(`Dashboard and terminal switched to ${event.target.value}`);
          }}>
            {clusterNames.map((cluster) => {
              const connection = connections.find((item) => item.context === cluster);
              const details = awsClusters.find((item) => item.name === cluster);
              const suffix = connection ? (connection.tunnel.mode === "none" ? "" : ` — via ${connection.tunnel.mode.toUpperCase()}`) : details ? " — no kubeconfig yet" : "";
              return <option key={cluster} value={cluster}>{cluster}{suffix}</option>;
            })}
          </select>
          <span className="only-cluster">{clusterNames.length} cluster{clusterNames.length === 1 ? "" : "s"}</span>
        </label>
        <div className="top-actions">
          <button className="icon-btn command-trigger" onClick={() => notify("Command palette ready — try the terminal below")}>⌕&nbsp; Search or run <span className="key">⌘ K</span></button>
          <PaletteControl palette={palette} open={paletteOpen} setOpen={setPaletteOpen} choose={choosePalette} />
          <button className="icon-btn" aria-label="Warning events" title="Show warning events" onClick={() => { setEventFilter("Warning"); setMobileTile("events"); }}>◔</button>
          <button className="icon-btn" aria-label="Help" onClick={() => notify("KubeMan help center will open here")}>?</button>
          <div className="avatar" title={user.email}>{initials(user.name)}</div>
          {ADMIN_PERMISSIONS.some((permission) => can(user, permission)) && <button className="admin-entry" onClick={() => setSection("admin")}>Admin</button>}<button className="admin-entry" onClick={signOut}>Sign out</button>
          <div className="mobile-menu-wrap">
            <button className="icon-btn mobile-menu-trigger" aria-label="Menu" aria-expanded={mobileMenuOpen} onClick={() => setMobileMenuOpen((open) => !open)}>☰</button>
            {mobileMenuOpen && <>
              <button className="mobile-menu-scrim" aria-label="Close menu" onClick={() => setMobileMenuOpen(false)} />
              <div className="mobile-menu" role="menu">
                <div className="mobile-menu-user"><div className="avatar">{initials(user.name)}</div><span><strong>{user.name}</strong><small>{user.email}</small></span></div>
                {tileCatalog.some((tile) => !visibleTiles.includes(tile.id) && can(user, tile.permission)) && <div className="mobile-menu-section"><small>Add tile</small>{tileCatalog.filter((tile) => !visibleTiles.includes(tile.id) && can(user, tile.permission)).map((tile) => <button key={tile.id} role="menuitem" onClick={() => { addTile(tile.id); setMobileTile(tile.id); setMobileMenuOpen(false); }}><span className="widget-icon">{tile.icon}</span>{tile.name}</button>)}</div>}
                <div className="mobile-menu-section"><small>Palette</small><div className="mobile-swatches">{["forest", "ocean", "ember", "violet"].map((value) => <button key={value} aria-label={value} className={palette === value ? "active" : ""} onClick={() => choosePalette(value)}><span className={`palette-swatch ${value}`} /></button>)}</div></div>
                {ADMIN_PERMISSIONS.some((permission) => can(user, permission)) && <button role="menuitem" onClick={() => { setMobileMenuOpen(false); setSection("admin"); }}>Administration</button>}
                <button role="menuitem" onClick={signOut}>Sign out</button>
              </div>
            </>}
          </div>
        </div>
      </header>

      <main className="main">
        <div className="workspace-bar">
          <span className="crumb"><strong>Operations workspace</strong></span>
          <span className={`health ${overview.data && overview.data.nodes.ready < overview.data.nodes.total ? "degraded" : ""} ${overview.error ? "down" : ""}`}><i className="cluster-dot" /> {liveContext
            ? overview.error ? "Unreachable" : overview.data ? (overview.data.nodes.total ? `${overview.data.nodes.ready}/${overview.data.nodes.total} nodes ready` : `${overview.data.summary.podsHealthy}/${overview.data.summary.pods} pods healthy`) : "Connecting…"
            : selectedClusterDetails ? `${selectedClusterDetails.status} · no kubeconfig` : "No cluster connected"}{selectedConnection?.version || selectedClusterDetails?.version ? ` · EKS ${selectedConnection?.version || selectedClusterDetails?.version}` : ""}</span>
          <span className="role-context" title={selectedConnection?.identityArn ?? selectedClusterDetails?.assignedRoleArn ?? "Connect AWS credentials to discover the assigned role"}>Role: {selectedConnection ? iamLabel(selectedConnection.roleArn || selectedConnection.identityArn) : selectedClusterDetails?.assignedRoleName ?? "not discovered"}</span>
          {selectedConnection && selectedConnection.tunnel.mode !== "none" && <TunnelBadge status={selectedConnection.tunnelStatus} mode={selectedConnection.tunnel.mode} />}
          {credentialAlert && <button className="cred-alert" onClick={() => fixCredentials(credentialAlert.credentialId)}>⚠ AWS credentials “{credentialAlert.credentialName}” {credentialAlert.credentialStatus} · Paste new</button>}
          <div className="workspace-tools">
            <div className="widget-picker">
              <button className="add-widget" aria-expanded={tileMenuOpen} onClick={() => setTileMenuOpen((open) => !open)}>＋ Add tile</button>
              {tileMenuOpen && <div className="widget-menu"><div className="widget-menu-head"><strong>Add to workspace</strong><span>{visibleTiles.length} of {tileCatalog.filter((tile) => can(user, tile.permission)).length} active</span></div>{tileCatalog.map((tile) => {
                const active = visibleTiles.includes(tile.id);
                return <button key={tile.id} disabled={active || !can(user, tile.permission)} title={can(user, tile.permission) ? undefined : "Your role does not include this tile"} onClick={() => addTile(tile.id)}><span className="widget-icon">{tile.icon}</span><span><strong>{tile.name}</strong><small>{tile.description}</small></span><b>{active ? "Added" : can(user, tile.permission) ? "+" : "🔒"}</b></button>;
              })}</div>}
            </div>
            {layout === 2 && <div className="layout-controls" aria-label="Split direction">
            <button
              title={`Change to ${splitDirection === "vertical" ? "horizontal" : "vertical"} split`}
              aria-label={`Change to ${splitDirection === "vertical" ? "horizontal" : "vertical"} split`}
              className={`layout-btn direction-toggle ${layout === 2 ? "active" : ""}`}
              onClick={() => {
                setSplitDirection((direction) => direction === "vertical" ? "horizontal" : "vertical");
              }}
            >{splitDirection === "vertical" ? "Ⅱ" : "＝"}</button>
            </div>}
          </div>
        </div>

        <div className={`workspace-grid layout-${layout} split-${splitDirection}`} style={gridStyle}>
          {visibleTiles.includes("resources") &&
          <Pane {...movementProps("resources")} id="resources" title="Kubernetes" subtitle={liveContext ? `${liveContext} · ${namespace || "all namespaces"}${overview.at ? ` · ${overview.error ? "failed" : "updated"} ${ago(new Date(overview.at).toISOString())} ago` : ""}` : selectedCluster} collapsed={collapsed.has("resources")} toggle={togglePane} remove={removeTile} actions={<><div className="segmented">{["Workloads", "Network", "AWS infra"].map((scope) => <button key={scope} className={resourceScope === scope ? "active" : ""} onClick={() => setResourceScope(scope)}>{scope}</button>)}</div>{liveContext && <NamespaceSelect value={namespace} options={overview.data?.namespaces ?? []} onChange={chooseNamespace} />}<button className={`tiny-btn ${overview.refreshing ? "spinning" : ""}`} title={overview.at ? `Refresh (updated ${ago(new Date(overview.at).toISOString())} ago)` : "Refresh"} aria-label="Refresh" onClick={() => setDataRevision((revision) => revision + 1)}>↻</button></>}>
            {resourceScope === "AWS infra" ? <AwsInfrastructure cluster={selectedClusterDetails} openAdmin={() => setSection("admin")} />
              : !liveContext ? noKubeconfig
                : <LiveState data={overview} what="cluster" retry={() => setDataRevision((revision) => revision + 1)} fix={liveFix}>{overview.data && <ResourcesView data={overview.data} scope={resourceScope} allNamespaces={!namespace} open={setDetailTarget} />}</LiveState>}
          </Pane>}

          {visibleTiles.includes("terminal") &&
          <Pane {...movementProps("terminal")} id="terminal" title="Terminal" subtitle={<><i className="live-dot" /> live · {selectedCluster}</>} terminal collapsed={collapsed.has("terminal")} toggle={togglePane} remove={removeTile} actions={<><span className="shell-badge">non-root</span><button className="tiny-btn" onClick={() => setShellRevision((revision) => revision + 1)}>↻</button></>}>
            <div className="terminal-tabs">{["bash", "kubectl", "helm", "aws"].map((tool) => <button key={tool} className={tool === terminalTool ? "term-tab active" : "term-tool"} title={tool === "bash" ? "Plain shell" : `Ready-made ${tool} commands for ${selectedCluster}${namespace ? ` / ${namespace}` : ""}`} onClick={() => setTerminalTool(tool)}>{tool}</button>)}</div>
            {terminalTool !== "bash" && <div className="terminal-commands">{terminalCommands(terminalTool, namespace).map((item) => <button key={item.label} title={item.command} onClick={() => runInTerminal(item.command, item.run)}>{item.label}</button>)}</div>}
            <div className="terminal-live">{shellUrl ? <iframe ref={terminalFrame} className="terminal-frame" src={shellUrl} title="KubeMan live Bash terminal" allow="clipboard-read; clipboard-write" /> : <div className="terminal-loading">Connecting to shell…</div>}</div>
            {shellUrl && <TouchTerminalBar frame={terminalFrame} revision={`${selectedCluster}:${shellRevision}`} notify={notify} />}
          </Pane>}

          {visibleTiles.includes("flow") &&
          <Pane {...movementProps("flow")} id="flow" title="Resource flow" subtitle={liveContext ? `traffic in · dependencies out · ${namespace || "all namespaces"}` : "traffic in · dependencies out"} collapsed={collapsed.has("flow")} toggle={togglePane} remove={removeTile} actions={<button className="tiny-btn" title="Refresh" aria-label="Refresh" onClick={() => setDataRevision((revision) => revision + 1)}>↻</button>}>
            {!liveContext ? noKubeconfig : overview.error && !overview.data && String(overview.details.code ?? "") ? <LiveState data={overview} what="cluster" retry={() => setDataRevision((revision) => revision + 1)} fix={liveFix}>{null}</LiveState>
              : <FlowView context={liveContext} namespace={namespace} namespaces={overview.data?.namespaces ?? []} chooseNamespace={chooseNamespace} revision={dataRevision} open={setDetailTarget} />}
          </Pane>}

          {visibleTiles.includes("nodes") &&
          <Pane {...movementProps("nodes")} id="nodes" title="Nodes" subtitle={liveContext ? `${liveContext} · capacity and live usage` : selectedCluster} collapsed={collapsed.has("nodes")} toggle={togglePane} remove={removeTile} actions={<button className="tiny-btn" title="Refresh" aria-label="Refresh" onClick={() => setDataRevision((revision) => revision + 1)}>↻</button>}>
            {!liveContext ? noKubeconfig : overview.error && !overview.data && String(overview.details.code ?? "") ? <LiveState data={overview} what="cluster" retry={() => setDataRevision((revision) => revision + 1)} fix={liveFix}>{null}</LiveState>
              : <NodesView context={liveContext} revision={dataRevision} open={setNodeTarget} />}
          </Pane>}

          {visibleTiles.includes("events") &&
          <Pane {...movementProps("events")} id="events" title="Events" subtitle={clusterEvents.data ? `${clusterEvents.data.total} events · ${clusterEvents.data.warnings} warnings${eventsPaused ? " · paused" : ""}` : liveContext ? `${liveContext} · ${namespace || "all namespaces"}` : selectedCluster} collapsed={collapsed.has("events")} toggle={togglePane} remove={removeTile} actions={<>{liveContext && <NamespaceSelect value={namespace} options={overview.data?.namespaces ?? []} onChange={chooseNamespace} />}<button className={`tiny-btn ${eventsPaused ? "active" : ""}`} title={eventsPaused ? "Resume live updates" : "Pause live updates"} aria-label={eventsPaused ? "Resume live updates" : "Pause live updates"} onClick={() => setEventsPaused((paused) => !paused)}>{eventsPaused ? "▶" : "Ⅱ"}</button><button className="tiny-btn" title="Download as JSON" aria-label="Download events as JSON" disabled={!clusterEvents.data} onClick={downloadEvents}>⇩</button></>}>
            {!liveContext ? noKubeconfig : <>
              <div className="event-filters">{([["All", clusterEvents.data?.total], ["Warning", clusterEvents.data?.warnings], ["Normal", clusterEvents.data ? clusterEvents.data.total - clusterEvents.data.warnings : undefined]] as const).map(([filter, count]) => <button key={filter} className={`filter-chip ${eventFilter === filter ? "active" : ""}`} onClick={() => setEventFilter(filter)}>{filter === "Warning" ? "Warnings" : filter}{count !== undefined ? ` ${count}` : ""}</button>)}</div>
              <LiveState data={clusterEvents} what="events" retry={() => setDataRevision((revision) => revision + 1)} fix={liveFix}>
                <div className="event-list">{filteredEvents.length ? filteredEvents.map((event, index) => <div className="event" key={`${event.time}-${event.namespace}-${event.name}-${event.reason}-${index}`}><span className="event-time" title={event.time ? new Date(event.time).toLocaleString() : ""}>{ago(event.time)}</span><i className={`event-dot ${event.type === "Warning" ? "warn" : ""}`} /><div className="event-text"><strong>{event.reason} · {event.kind.toLowerCase()}/{event.name}</strong><span>{event.message}{event.count > 1 ? ` (×${event.count})` : ""}{!namespace && event.namespace ? ` · ${event.namespace}` : ""}</span></div></div>) : <div className="tile-state small"><p>{eventFilter === "All" ? "No events right now. Kubernetes keeps events for about an hour." : `No ${eventFilter.toLowerCase()} events.`}</p></div>}</div>
              </LiveState>
            </>}
          </Pane>}

          {visibleTiles.length === 0 && <div className="empty-workspace"><span>＋</span><h2>Your workspace is empty</h2><p>Add a Kubernetes, terminal, flow, nodes or events tile to begin.</p><button className="primary" onClick={() => setTileMenuOpen(true)}>Add your first tile</button></div>}

          {(layout > 2 || (layout === 2 && splitDirection === "vertical")) && <button className="resize-handle resize-x" aria-label="Resize columns" onPointerDown={(event) => startResize("x", event)}><span /></button>}
          {(layout === 4 || layout === 3 || (layout === 2 && splitDirection === "horizontal")) && <button className={`resize-handle resize-y ${layout === 3 ? "right-only" : ""}`} aria-label="Resize rows" onPointerDown={(event) => startResize("y", event)}><span /></button>}
        </div>
        {visibleTiles.length > 0 && <nav className="mobile-tabs" aria-label="Workspace tiles">{visibleTiles.map((id) => {
          const tile = tileCatalog.find((item) => item.id === id);
          return <button key={id} className={activeMobileTile === id ? "active" : ""} aria-current={activeMobileTile === id ? "page" : undefined} onClick={() => setMobileTile(id)}><span>{tile?.icon}</span><small>{MOBILE_TILE_LABELS[id]}</small></button>;
        })}</nav>}
      </main>

      {renewTarget && !modal && !detailTarget && !nodeTarget && <RenewPopup key={renewTarget.key} candidate={renewTarget} canManage={can(user, "credentials:manage")} later={() => setSnoozed((current) => ({ ...current, [renewTarget.key]: snoozeUntil(20) }))} editConnection={(item) => openConnection({ existing: item })} renewed={credsetDone} />}
      {nodeTarget && liveContext && !detailTarget && <NodePanel key={nodeTarget} context={liveContext} name={nodeTarget} canManage={can(user, "resources:manage")} close={() => setNodeTarget(null)} openObject={(ref) => setDetailTarget(ref)} notify={(message) => { notify(message); setDataRevision((revision) => revision + 1); }} />}
      {detailTarget && liveContext && <DetailPanel key={`${detailTarget.kind}/${detailTarget.namespace}/${detailTarget.name}`} context={liveContext} target={detailTarget} canManage={can(user, "resources:manage")} canTerminal={can(user, "terminal:use")} close={() => setDetailTarget(null)} open={setDetailTarget} runInTerminal={runInTerminal} notify={(message) => { notify(message); setDataRevision((revision) => revision + 1); }} />}
      {modalElement}
      {toast && <div className="toast">✓&nbsp;&nbsp;{toast}</div>}
    </div>
  );
}

function Pane({ id, title, subtitle, collapsed, toggle, remove, actions, terminal, children, position, total, dragging, mobileActive, move, dragStart, dragEnd, drop }: { id: PaneId; title: string; subtitle: React.ReactNode; collapsed: boolean; toggle: (id: PaneId) => void; remove: (id: PaneId) => void; actions: React.ReactNode; terminal?: boolean; children: React.ReactNode; position: number; total: number; dragging: boolean; mobileActive: boolean; move: (id: PaneId, change: -1 | 1) => void; dragStart: (event: ReactDragEvent<HTMLElement>) => void; dragEnd: () => void; drop: () => void }) {
  return <section style={{ order: position }} className={`pane pane-position-${position} ${terminal ? "terminal-pane" : ""} ${collapsed ? "pane-collapsed" : ""} ${dragging ? "pane-dragging" : ""} ${mobileActive ? "mobile-active" : ""}`} onDragOver={(event) => { event.preventDefault(); event.dataTransfer.dropEffect = "move"; }} onDrop={(event) => { event.preventDefault(); drop(); }}><div className="pane-head"><span className="tile-drag" draggable onDragStart={dragStart} onDragEnd={dragEnd} role="button" tabIndex={0} aria-label={`Drag ${title} tile to a new position`} title="Drag to move tile">⠿</span><button className="pane-fold" onClick={() => toggle(id)} aria-label={`${collapsed ? "Expand" : "Collapse"} ${title}`}>{collapsed ? "›" : "⌄"}</button><span className="pane-title">{title}</span><span className="pane-subtitle">{subtitle}</span><div className="pane-actions"><span className="tile-move-controls"><button disabled={position <= 0} onClick={() => move(id, -1)} aria-label={`Move ${title} to previous position`} title="Move to previous position">←</button><button disabled={position >= total - 1} onClick={() => move(id, 1)} aria-label={`Move ${title} to next position`} title="Move to next position">→</button></span>{actions}<button className="tiny-btn pane-remove" onClick={() => remove(id)} aria-label={`Remove ${title} tile`}>×</button></div></div><div className="pane-content">{children}</div></section>;
}

type LiveData = { data: unknown; error: string; details: Record<string, unknown>; loading: boolean; refreshing: boolean };
type LiveFix = { credentials: (credentialId?: string) => void; admin: () => void; access: () => void; canFixCredentials: boolean };

/** The action that fixes a failing cluster view, by the server's error code. */
function FixAction({ details, fix }: { details: Record<string, unknown>; fix: LiveFix }) {
  const code = String(details.code ?? "");
  if (code.startsWith("credentials_")) {
    return fix.canFixCredentials
      ? <button className="primary" onClick={() => fix.credentials(String(details.credentialId ?? ""))}>Paste new credentials</button>
      : <span className="tile-hint">Ask an administrator to refresh the AWS credentials.</span>;
  }
  if (code === "unauthorized" || code === "forbidden") return <button className="primary" onClick={fix.access}>Fix cluster access</button>;
  if (code === "tunnel_down" || code === "unreachable") return <button className="secondary" onClick={fix.admin}>Open cluster connections</button>;
  return null;
}

const ERROR_TITLES: Record<string, string> = {
  credentials_expired: "AWS credentials expired", credentials_invalid: "AWS rejected the credentials",
  unauthorized: "The cluster doesn’t know this IAM identity", forbidden: "Not allowed to read this", tunnel_down: "The tunnel is down",
  unreachable: "Can’t reach the Kubernetes API", timeout: "The Kubernetes API is not answering",
};

function LiveState({ data, what, retry, fix, children }: { data: LiveData; what: string; retry: () => void; fix: LiveFix; children: React.ReactNode }) {
  const code = String(data.details.code ?? "");
  if (data.loading && !data.data) return <div className="tile-state"><i className="tile-spinner" /><p>Loading {what}…</p></div>;
  if (data.error && !data.data) return <div className={`tile-state error ${code.startsWith("credentials_") ? "credentials" : ""}`}>
    <span className="tile-state-icon">{code.startsWith("credentials_") ? "⚿" : "!"}</span>
    <strong>{ERROR_TITLES[code] ?? `Couldn’t read the ${what}`}</strong><p>{data.error}</p>
    <div className="tile-actions"><FixAction details={data.details} fix={fix} /><button className="secondary" onClick={retry} disabled={data.refreshing}>{data.refreshing ? "Trying…" : "Try again"}</button></div>
  </div>;
  return <>{data.error && <div className={`tile-banner ${code ? "error" : ""}`} title={data.error}><span><b>{ERROR_TITLES[code] ?? "Update failed"}</b> — showing data from before. {data.error}</span><FixAction details={data.details} fix={fix} /></div>}{children}</>;
}

function ClusterEmpty({ cluster, discovered, example, canConnect, connect, openAdmin }: { cluster: string; discovered?: AwsCluster; example: boolean; canConnect: boolean; connect: () => void; openAdmin: () => void }) {
  return <div className="tile-state">
    <span className="tile-state-icon">⎈</span>
    <strong>{example ? "No cluster connected yet" : `No kubeconfig for ${cluster} yet`}</strong>
    <p>{example ? "Connect an EKS cluster to see its pods, services and events here." : discovered ? "This cluster was discovered in AWS but has no kubeconfig context. Get one to see its workloads here and use it in the terminal." : "Pick a cluster with a kubeconfig in the cluster selector."}</p>
    {canConnect ? <button className="primary" onClick={connect}>Get kubeconfig</button> : <button className="secondary" onClick={openAdmin}>Open Administration</button>}
  </div>;
}

function NamespaceSelect({ value, options, onChange }: { value: string; options: string[]; onChange: (value: string) => void }) {
  const list = value && !options.includes(value) ? [value, ...options] : options;
  return <select className="ns-select" aria-label="Namespace" value={value} onChange={(event) => onChange(event.target.value)}><option value="">All namespaces</option>{list.map((name) => <option key={name} value={name}>{name}</option>)}</select>;
}



function ResourcesView({ data, scope, allNamespaces, open }: { data: ClusterOverview; scope: string; allNamespaces: boolean; open: (ref: ObjectRef) => void }) {
  const { summary } = data;
  const [view, setView] = useState<"workloads" | "pods">(() => {
    try { return window.localStorage.getItem("kubeman-workload-view") === "pods" ? "pods" : "workloads"; } catch { return "workloads"; }
  });
  function chooseView(value: "workloads" | "pods") {
    setView(value);
    try { window.localStorage.setItem("kubeman-workload-view", value); } catch { /* Storage unavailable. */ }
  }
  return <>
    <div className="resource-summary">
      <div className="summary-item"><strong className={summary.podsHealthy < summary.pods ? "warn" : ""}>{summary.podsHealthy}/{summary.pods}</strong><span>Pods healthy</span></div>
      <div className="summary-item"><strong className={summary.workloadsHealthy < summary.workloads ? "warn" : ""}>{summary.workloadsHealthy}/{summary.workloads}</strong><span>Workloads ready</span></div>
      <div className="summary-item"><strong>{summary.services}</strong><span>Services{summary.ingresses ? ` · ${summary.ingresses} ingress` : ""}</span></div>
      <div className="summary-item"><strong className={data.nodes.ready < data.nodes.total ? "warn" : ""}>{data.nodes.total ? `${data.nodes.ready}/${data.nodes.total}` : "—"}</strong><span>Nodes ready</span></div>
    </div>
    {data.warnings.length > 0 && <div className="tile-banner" title={data.warnings.join("\n")}>Some resources are hidden by Kubernetes permissions: {data.warnings[0]}</div>}
    {scope === "Network" ? <div className="resource-table clickable">
      <div className="table-row table-head"><span>Service</span><span>Type</span><span>Address</span><span>Ports</span></div>
      {data.services.map((service) => <button className="table-row" key={`${service.namespace}/${service.name}`} onClick={() => open({ kind: "Service", namespace: service.namespace, name: service.name })}><div className="resource-name"><span className="kind">SVC</span><span className="resource-label"><b>{service.name}</b>{allNamespaces && <small>{service.namespace}</small>}</span></div><span>{service.type}</span><span className="mono-cell" title={service.external.join(", ")}>{service.external[0] ?? service.clusterIP}</span><span className="mono-cell" title={service.ports.join(", ")}>{service.ports.join(", ") || "—"}</span></button>)}
      {data.ingresses.map((ingress) => <button className="table-row" key={`ing/${ingress.namespace}/${ingress.name}`} onClick={() => open({ kind: "Ingress", namespace: ingress.namespace, name: ingress.name })}><div className="resource-name"><span className="kind">IN</span><span className="resource-label"><b>{ingress.name}</b><small>{[allNamespaces ? ingress.namespace : "", ingress.hosts.join(", ")].filter(Boolean).join(" · ")}</small></span></div><span>Ingress{ingress.className ? ` (${ingress.className})` : ""}</span><span className="mono-cell" title={ingress.address}>{ingress.address || "—"}</span><span className="mono-cell">→ {ingress.backends.join(", ") || "—"}</span></button>)}
      {!data.services.length && !data.ingresses.length && <div className="tile-state small"><p>No services here.</p></div>}
    </div> : <>
      <InsightsStrip insights={data.insights} total={data.insightTotal} open={open} />
      <div className="view-chips"><button className={view === "workloads" ? "active" : ""} onClick={() => chooseView("workloads")}>Workloads {summary.workloads}</button><button className={view === "pods" ? "active" : ""} onClick={() => chooseView("pods")}>Pods {summary.pods}</button><span className="view-hint">Click a row for details, logs and actions</span></div>
      {view === "workloads" ? <WorkloadsTable workloads={data.workloads} allNamespaces={allNamespaces} open={open} /> : <div className="resource-table clickable">
        <div className="table-row table-head"><span>Pod</span><span>Status</span><span>{data.metrics ? "CPU · Mem" : "Ready"}</span><span>Age</span></div>
        {data.pods.map((pod) => <button className="table-row" key={`${pod.namespace}/${pod.name}`} title={`${pod.namespace}/${pod.name}${pod.node ? ` on ${pod.node}` : ""}`} onClick={() => open({ kind: "Pod", namespace: pod.namespace, name: pod.name })}><div className="resource-name"><span className="kind">{KIND_SHORT[pod.ownerKind] ?? "P"}</span><span className="resource-label"><b>{pod.name}</b><small>{[allNamespaces ? pod.namespace : "", pod.owner ? `${pod.ownerKind.toLowerCase()}/${pod.owner}` : ""].filter(Boolean).join(" · ")}</small></span></div><span className={pod.healthy ? "status-ok" : pod.phase === "Pending" ? "status-warn" : "status-bad"}>{pod.status}{pod.restarts ? ` · ${pod.restarts}↻` : ""}</span><span className="mono-cell">{data.metrics ? (pod.cpuMillis !== null ? `${pod.cpuMillis}m · ${Math.round((pod.memoryBytes ?? 0) / 1048576)}Mi` : "—") : pod.ready}</span><span>{ago(pod.createdAt)}</span></button>)}
        {!data.pods.length && <div className="tile-state small"><p>No pods in this namespace.</p></div>}
        {data.podsTruncated && <div className="tile-banner">Showing the first {data.pods.length} pods (problems first). Pick a namespace to narrow it down.</div>}
      </div>}
    </>}
  </>;
}

/** The xterm.js instance ttyd exposes as window.term inside the (same-origin) terminal iframe. */
type TtydTerminal = {
  input?: (data: string, wasUserInput?: boolean) => void;
  _core?: { coreService?: { triggerDataEvent: (data: string, wasUserInput?: boolean) => void } };
  options: { fontSize?: number };
  focus: () => void;
  fit?: () => void;
};

function terminalIn(frame: RefObject<HTMLIFrameElement | null>): TtydTerminal | null {
  try { return (frame.current?.contentWindow as unknown as { term?: TtydTerminal } | null)?.term ?? null; } catch { return null; }
}

/** Send keystrokes to the shell as if typed (xterm >= 5.4 has input(); older ttyd builds only the internal hook). */
function typeIntoTerminal(frame: RefObject<HTMLIFrameElement | null>, data: string) {
  const term = terminalIn(frame);
  if (typeof term?.input === "function") term.input(data, true);
  else if (term?._core?.coreService) term._core.coreService.triggerDataEvent(data, true);
  else return false;
  return true;
}

const TERMINAL_KEYS: [string, string, string][] = [
  ["Esc", "\x1b", "Escape"], ["Tab", "\t", "Tab (completion)"], ["^C", "\x03", "Ctrl+C (interrupt)"], ["^D", "\x04", "Ctrl+D (exit / end of input)"],
  ["^L", "\x0c", "Ctrl+L (clear screen)"], ["^R", "\x12", "Ctrl+R (search history)"], ["↑", "\x1b[A", "Up / previous command"], ["↓", "\x1b[B", "Down / next command"],
  ["←", "\x1b[D", "Left"], ["→", "\x1b[C", "Right"], ["|", "|", "Pipe"], ["~", "~", "Tilde"], ["-", "-", "Dash"], ["/", "/", "Slash"],
];
const TERMINAL_SNIPPETS = [
  "k get pods -A", "k get nodes -o wide", "k get events -A --sort-by=.lastTimestamp | tail -20", "k get deploy -A",
  "k top pods -A", "k logs --tail=100 -f ", "k describe pod ", "k config get-contexts",
];
const HISTORY_KEY = "kubeman-term-history";
const FONT_KEY = "kubeman-term-font";

function readHistory(): string[] {
  try { const saved = JSON.parse(window.localStorage.getItem(HISTORY_KEY) ?? "[]"); return Array.isArray(saved) ? saved.filter((item) => typeof item === "string").slice(0, 12) : []; } catch { return []; }
}

/**
 * Touch mode for the terminal (shown on phones and other touch screens by CSS):
 * a native command field (no autocorrect, no zoom, proper Enter) plus the keys
 * phone keyboards lack. Typed text goes to the shell line first, then the key,
 * so Tab completes and Run executes exactly what a keyboard would.
 */
function TouchTerminalBar({ frame, revision, notify }: { frame: RefObject<HTMLIFrameElement | null>; revision: string; notify: (message: string) => void }) {
  const [text, setText] = useState("");
  const [history, setHistory] = useState<string[]>(() => typeof window === "undefined" ? [] : readHistory());
  const input = useRef<HTMLInputElement>(null);

  // Apply the saved (or phone default) font size whenever the shell (re)loads.
  useEffect(() => {
    let saved = 0;
    try { saved = Number(window.localStorage.getItem(FONT_KEY)) || 0; } catch { /* Storage unavailable. */ }
    // Phones default to a smaller font: ~60 columns instead of ~50 on a 390px screen.
    if (!saved && window.matchMedia("(max-width: 760px)").matches) saved = 11;
    if (!saved) return;
    let tries = 0;
    const timer = window.setInterval(() => {
      const term = terminalIn(frame);
      if (term || ++tries > 40) window.clearInterval(timer);
      if (term) { term.options.fontSize = saved; term.fit?.(); }
    }, 250);
    return () => window.clearInterval(timer);
  }, [frame, revision]);

  function send(key: string) {
    const command = text;
    if (!typeIntoTerminal(frame, command + key)) { notify("The terminal is still connecting"); return; }
    setText("");
    if (key === "\r" && command.trim()) {
      const next = [command.trim(), ...history.filter((item) => item !== command.trim())].slice(0, 12);
      setHistory(next);
      try { window.localStorage.setItem(HISTORY_KEY, JSON.stringify(next)); } catch { /* Storage unavailable. */ }
    }
  }

  function zoom(change: number) {
    const term = terminalIn(frame);
    if (!term) { notify("The terminal is still connecting"); return; }
    const size = Math.max(9, Math.min(22, (term.options.fontSize ?? 13) + change));
    term.options.fontSize = size;
    term.fit?.();
    try { window.localStorage.setItem(FONT_KEY, String(size)); } catch { /* Storage unavailable. */ }
  }

  const chips = [...history.slice(0, 4), ...TERMINAL_SNIPPETS.filter((item) => !history.slice(0, 4).includes(item))].slice(0, 10);
  // Keep the phone keyboard open (and the layout still) while tapping keys and Run.
  const keep = (event: ReactPointerEvent) => event.preventDefault();
  return <div className="term-mobile">
    <div className="term-chips" aria-label="Command suggestions">{chips.map((chip) => <button key={chip} type="button" onPointerDown={keep} onClick={() => { setText(chip); input.current?.focus(); }}>{chip}</button>)}</div>
    <div className="term-keys" role="toolbar" aria-label="Terminal keys">{TERMINAL_KEYS.map(([label, data, title]) => <button key={label} type="button" title={title} aria-label={title} onPointerDown={keep} onClick={() => send(data)}>{label}</button>)}<span className="term-keys-gap" /><button type="button" title="Smaller text" aria-label="Smaller text" onPointerDown={keep} onClick={() => zoom(-1)}>A−</button><button type="button" title="Larger text" aria-label="Larger text" onPointerDown={keep} onClick={() => zoom(1)}>A+</button></div>
    <form className="term-composer" onSubmit={(event) => { event.preventDefault(); send("\r"); }}>
      <span aria-hidden="true">$</span>
      <input ref={input} value={text} onChange={(event) => setText(event.target.value)} placeholder="Type a command…" aria-label="Command" autoCapitalize="off" autoCorrect="off" autoComplete="off" spellCheck={false} enterKeyHint="send" />
      <button type="button" className="term-type-direct" title="Type directly in the terminal (for vim, less, prompts)" aria-label="Type directly in the terminal" onClick={() => terminalIn(frame)?.focus()}>⌨</button>
      <button type="submit" className="term-run" onPointerDown={keep}>Run</button>
    </form>
  </div>;
}

function PaletteControl({ palette, open, setOpen, choose }: { palette: string; open: boolean; setOpen: (open: boolean) => void; choose: (palette: string) => void }) {
  return <div className="palette-wrap"><button className="icon-btn palette-trigger" aria-label="Change color palette" aria-expanded={open} onClick={() => setOpen(!open)}><span className={`palette-swatch ${palette}`} /></button>{open && <div className="palette-menu" role="menu">{[["forest", "Forest"], ["ocean", "Ocean"], ["ember", "Ember"], ["violet", "Violet"]].map(([value, label]) => <button key={value} role="menuitem" className={palette === value ? "active" : ""} onClick={() => choose(value)}><span className={`palette-swatch ${value}`} /><span>{label}</span>{palette === value && <b>✓</b>}</button>)}</div>}</div>;
}

function AdminHeader({ user, palette, paletteOpen, setPaletteOpen, choosePalette, onBack, signOut }: { user: User; signOut: () => void; palette: string; paletteOpen: boolean; setPaletteOpen: (open: boolean) => void; choosePalette: (palette: string) => void; onBack: () => void }) {
  return <header className="admin-topbar"><div className="brand"><div className="brand-mark">KM</div><span>KubeMan</span></div><span className="admin-divider"/><strong className="admin-product">Administration</strong><div className="top-actions"><PaletteControl palette={palette} open={paletteOpen} setOpen={setPaletteOpen} choose={choosePalette}/><div className="avatar" title={user.email}>{initials(user.name)}</div><button className="secondary back-console admin-signout" onClick={signOut}>Sign out</button><button className="secondary back-console" onClick={onBack}>← Kubernetes console</button></div></header>;
}

function AwsInfrastructure({ cluster, openAdmin }: { cluster?: AwsCluster; openAdmin: () => void }) {
  if (!cluster) return <div className="infra-empty"><span>AWS</span><strong>No AWS infrastructure discovered yet</strong><p>Add an AWS profile or credentials in Administration to pull EKS, VPC, subnet, endpoint IP, security group, and role details.</p><button className="primary" onClick={openAdmin}>Open AWS credentials</button></div>;
  return <div className="infra-view">
    <div className="infra-identity"><div><span>Authenticated role</span><strong title={cluster.assignedRoleArn}>{cluster.assignedRoleName}</strong><small>{cluster.assignedRoleArn}</small></div><b>{cluster.accountId} · {cluster.region}</b></div>
    <div className="infra-summary"><InfraMetric label="VPC" value={cluster.vpc.VpcId || "—"} detail={cluster.vpc.CidrBlock || "CIDR unavailable"}/><InfraMetric label="Subnets" value={String(cluster.subnets.length)} detail={`${new Set(cluster.subnets.map((subnet) => subnet.AvailabilityZone)).size} availability zones`}/><InfraMetric label="Endpoint IPs" value={String(cluster.endpointIps.length)} detail={cluster.endpointPrivateAccess ? "Private access enabled" : "Public endpoint"}/><InfraMetric label="Security groups" value={String(cluster.securityGroups.length)} detail={`Service CIDR ${cluster.networkConfig.serviceIpv4Cidr || cluster.networkConfig.serviceIpv6Cidr || "—"}`}/></div>
    <div className="infra-columns"><section><h4>Subnets</h4>{cluster.subnets.map((subnet) => <div className="infra-row" key={subnet.SubnetId}><div><strong>{subnet.SubnetId}</strong><span>{subnet.AvailabilityZone} · {subnet.CidrBlock}</span></div><b>{subnet.AvailableIpAddressCount?.toLocaleString() ?? "—"} IPs</b></div>)}</section><section><h4>Security groups & endpoint</h4>{cluster.securityGroups.map((group) => <div className="infra-row" key={group.GroupId}><div><strong>{group.GroupName || group.GroupId}</strong><span>{group.GroupId} · {group.Description}</span></div></div>)}<div className="endpoint-card"><strong>{cluster.endpointPrivateAccess ? "Private" : "Public"} Kubernetes API</strong><span>{cluster.endpoint}</span><small>{cluster.endpointIps.join(" · ") || "Endpoint IPs resolve inside the connected network"}</small></div></section></div>
  </div>;
}

function InfraMetric({ label, value, detail }: { label: string; value: string; detail: string }) { return <div><span>{label}</span><strong>{value}</strong><small>{detail}</small></div>; }

function AdminView({ user, clusters, connections, onKubeconfig, onAccess, credsets, onCredset, onCheckCredset, onDeleteCredset, testResults, onCredential, onConnection, onRemove, onTest, notify }: { user: User; clusters: AwsCluster[]; connections: ClusterConnection[]; onKubeconfig: (context: string) => void; onAccess: (context: string) => void; credsets: Credset[]; onCredset: (credset: Credset | null) => void; onCheckCredset: (credset: Credset) => void; onDeleteCredset: (credset: Credset) => void; testResults: Record<string, TestResult>; onCredential: () => void; onConnection: (draft: ConnectionDraft) => void; onRemove: (item: ClusterConnection) => void; onTest: (item: ClusterConnection) => void; notify: (message: string) => void }) {
  const access = useAccess(user);
  const [inviteOpen, setInviteOpen] = useState(false);
  const canCredentials = can(user, "credentials:manage");
  // Connections hold AWS / SSH keys, so they need both (the gateway checks the same).
  const canConnections = canCredentials && can(user, "clusters:manage");
  const admins = access.members.filter((member) => member.roleId === "admin" && member.status === "active").length;
  const [auditRevision, setAuditRevision] = useState(0);
  const auditStats = useAuditStats(can(user, "audit:view"), auditRevision);
  return <main className="admin-page admin-standalone"><div className="admin-titlebar"><div><span className="admin-kicker">Organization controls</span><h1>Workspace administration</h1><p>Identity, credentials, retention, and storage—separate from day-to-day cluster operations.</p></div>{can(user, "users:manage") && <button className="primary" onClick={() => setInviteOpen(true)}>+ Invite member</button>}</div><div className="stat-grid admin-stats"><div className="stat-card"><span>Active members</span><strong>{can(user, "users:view") ? access.members.filter((member) => member.status === "active").length : "—"}</strong><small>{can(user, "users:view") ? `${admins} administrator${admins === 1 ? "" : "s"} · ${access.members.filter((member) => member.status === "invited").length} invited` : "Not permitted to view"}</small></div><div className="stat-card"><span>Discovered EKS clusters</span><strong>{clusters.length}</strong><small>{clusters.length ? `${new Set(clusters.map((item) => item.accountId)).size} AWS account${new Set(clusters.map((item) => item.accountId)).size === 1 ? "" : "s"}` : "Connect AWS to discover"}</small></div><div className="stat-card"><span>Cluster connections</span><strong>{connections.length}</strong><small>{connections.length ? `${connections.filter((item) => item.tunnel.mode !== "none").length} through a tunnel` : "None yet"}</small></div><div className="stat-card"><span>Audit log</span><strong>{auditStats.data ? auditStats.data.count.toLocaleString() : "—"}</strong><small>{auditStats.data ? `${auditStats.data.settings.retentionDays ? `kept ${auditStats.data.settings.retentionDays} days` : "kept forever"}${auditStats.data.settings.s3.enabled ? ` · S3 ${auditStats.data.settings.s3Status.lastError ? "failing" : "on"}` : ""}` : can(user, "audit:view") ? "Loading…" : "Not permitted to view"}</small></div></div><div className="admin-sections">
    {can(user, "users:view") && <UsersPanel user={user} access={access} notify={notify} invite={() => setInviteOpen(true)} />}
    {can(user, "users:view") && <RolesPanel user={user} access={access} notify={notify} />}
    {can(user, "audit:view") && <details className="admin-card admin-fold" open><summary><div><strong>Audit log</strong><span>Every sign-in and change made through KubeMan: who, what, where, the outcome, and YAML diffs</span></div><b>{auditStats.data ? `${auditStats.data.count.toLocaleString()} events` : ""}</b></summary><div className="admin-card-body"><AuditPanel stats={auditStats.data} /></div></details>}
    {can(user, "audit:view") && <details className="admin-card admin-fold"><summary><div><strong>Audit retention & S3 archive</strong><span>How long events stay in KubeMan, and copying them to your own S3 bucket</span></div><b className={auditStats.data?.settings.s3Status.lastError && auditStats.data.settings.s3.enabled ? "bad" : ""}>{auditStats.data ? (auditStats.data.settings.s3.enabled ? (auditStats.data.settings.s3Status.lastError ? "S3 upload failing" : `S3 · ${auditStats.data.settings.s3.bucket}`) : "Local only") : ""}</b></summary><div className="admin-card-body"><AuditSettings user={user} stats={auditStats.data} credentials={credsets} reload={() => setAuditRevision((value) => value + 1)} notify={notify} /></div></details>}
    <details className="admin-card admin-fold" open><summary><div><strong>EKS discovery</strong><span>Find EKS clusters and their network with saved credentials, a mounted profile or temporary keys</span></div><b>{clusters.length ? `${clusters.length} clusters` : "Not connected"}</b></summary><div className="admin-card-body"><div className="vault-notice"><span>◆</span><div><strong>Discover without storing raw secret values</strong><p>Access keys are used only for the discovery request. Cluster details and the assigned role are saved persistently.</p></div>{canCredentials && <button className="primary" onClick={onCredential}>{clusters.length ? "Refresh discovery" : "+ Connect & discover"}</button>}</div>{clusters.length ? <div className="discovered-clusters">{clusters.map((item) => { const linked = connections.find((connection) => connection.clusterName === item.name && connection.region === item.region); return <div className="discovered-cluster with-action" key={`${item.region}:${item.name}`}><div className="credential-icon">EKS</div><div><strong>{item.name}</strong><span>{item.region} · Kubernetes {item.version} · {item.vpc.VpcId} · {item.endpointPublicAccess ? "public" : "private"} endpoint</span><small title={item.assignedRoleArn}>Role: {item.assignedRoleName}</small></div><em className="healthy">{item.status}</em>{linked ? <span className="linked-context" title="Kubeconfig context">⎈ {linked.context}</span> : canConnections ? <button className="secondary" onClick={() => onConnection({ clusterName: item.name, region: item.region })}>Get kubeconfig</button> : <span />}</div>; })}</div> : <div className="credential-grid">{credentials.slice(0, 1).map(([name,type,account,status,rotated]) => <div className="credential-card muted-card" key={name}><div className="credential-icon">AWS</div><div><strong>Example: {name}</strong><span>{type} · account {account}</span><small>Connect credentials to replace this example</small></div><em className="healthy">{status}</em><button className="tiny-btn">•••</button></div>)}</div>}</div></details>
    <CredentialsPanel credsets={credsets} canManage={canCredentials} onAdd={() => onCredset(null)} onUpdate={onCredset} onCheck={onCheckCredset} onDelete={onDeleteCredset} />
    <ConnectionsPanel connections={connections} results={testResults} canManage={canConnections} onKubeconfig={onKubeconfig} onAccess={onAccess} onAdd={() => onConnection({})} onEdit={(item) => onConnection({ existing: item })} onRemove={onRemove} onTest={onTest} />
  </div>{inviteOpen && <InviteModal access={access} close={() => setInviteOpen(false)} done={(message) => { setInviteOpen(false); notify(message); }} />}</main>;
}


const CREDENTIALS_PLACEHOLDER = `Paste any of:
export AWS_ACCESS_KEY_ID="ASIA…"
export AWS_SECRET_ACCESS_KEY="…"
export AWS_SESSION_TOKEN="…"

— or a credentials block (aws_access_key_id = …), or JSON from aws sts assume-role`;

/** "expired about 2h ago" for a credential set, or a plain "have expired". */
function expiredText(credset?: Credset) {
  if (!credset?.expiresAt || new Date(credset.expiresAt).getTime() > Date.now()) return "have expired";
  return `expired ${credset.expiresEstimated ? "about " : ""}${span(credset.expiresAt)} ago`;
}

function snoozeUntil(minutes: number) { return Date.now() + minutes * 60000; }
function isSnoozed(until: number | undefined) { return Boolean(until && until > Date.now()); }

/** "3h 12m" between now and an ISO time (either direction). */
function span(iso: string) {
  const minutes = Math.round(Math.abs(Date.now() - new Date(iso).getTime()) / 60000);
  if (!iso || Number.isNaN(minutes)) return "";
  if (minutes < 1) return "<1m";
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? `${hours}h${minutes % 60 ? ` ${minutes % 60}m` : ""}` : `${Math.floor(hours / 24)}d`;
}

/** Status of a credential set, including expiry worked out on this device. */
function credsetState(item: Credset): { label: string; tone: "ok" | "warn" | "bad" | "muted"; expiry: string } {
  const left = item.expiresAt ? new Date(item.expiresAt).getTime() - Date.now() : NaN;
  const approx = item.expiresEstimated ? "~" : "";
  let expiry = "";
  if (!Number.isNaN(left)) expiry = left > 0 ? `${approx}expires in ${span(item.expiresAt)}` : `${approx}expired ${span(item.expiresAt)} ago`;
  if (item.status === "expired" || (!Number.isNaN(left) && left <= 0 && !item.expiresEstimated)) return { label: "expired", tone: "bad", expiry };
  if (item.status === "invalid") return { label: "rejected", tone: "bad", expiry };
  if (item.status === "error") return { label: "check failed", tone: "warn", expiry };
  if (!Number.isNaN(left) && left <= 15 * 60000) return { label: left > 0 ? "expiring soon" : "may have expired", tone: "warn", expiry };
  return { label: item.status === "ok" ? "working" : "not checked", tone: item.status === "ok" ? "ok" : "muted", expiry };
}

type RenewCandidate = { key: string; reason: "expired" | "rejected"; credset?: Credset; connection?: ClusterConnection; contexts: string[] };

/** Credentials that stopped working for something in use: saved sets, a
 * connection's own keys, or a mounted profile (tunnels report AWS errors too). */
function renewCandidates(credsets: Credset[], connections: ClusterConnection[], selected: string, liveCredentialId: string): RenewCandidate[] {
  const found = new Map<string, RenewCandidate>();
  for (const credset of credsets) {
    const state = credsetState(credset);
    const broken = credset.status === "expired" || credset.status === "invalid" || (state.label === "expired") || credset.id === liveCredentialId;
    if (broken && (credset.usedBy.length || credset.id === liveCredentialId)) {
      found.set(`cred:${credset.id}`, { key: `cred:${credset.id}`, reason: credset.status === "invalid" ? "rejected" : "expired", credset, contexts: credset.usedBy });
    }
  }
  for (const connection of connections) {
    const problem = connection.tunnelStatus?.credentials;
    if (!problem) continue;
    const reason = problem === "invalid" ? "rejected" : "expired";
    if (connection.auth === "credentials" && connection.credentialId) {
      const credset = credsets.find((item) => item.id === connection.credentialId);
      if (credset && !found.has(`cred:${credset.id}`)) found.set(`cred:${credset.id}`, { key: `cred:${credset.id}`, reason, credset, contexts: credset.usedBy });
    } else {
      found.set(`conn:${connection.context}`, { key: `conn:${connection.context}`, reason, connection, contexts: [connection.context] });
    }
  }
  return [...found.values()].sort((a, b) => Number(b.contexts.includes(selected)) - Number(a.contexts.includes(selected)));
}

/** A small, non-blocking card: paste new keys right here when AWS stops accepting them. */
function RenewPopup({ candidate, canManage, later, editConnection, renewed }: { candidate: RenewCandidate; canManage: boolean; later: () => void; editConnection: (item: ClusterConnection) => void; renewed: (result: { credential: Credset; refreshed: string[] }) => Promise<void> }) {
  const [text, setText] = useState("");
  const { busy, error, run } = useSubmit(async (body: Record<string, unknown>) => renewed(await api<{ credential: Credset; refreshed: string[] }>("/_km/aws/credentials", { method: "POST", body })));
  const { credset, connection } = candidate;
  const what = credset ? `“${credset.name}”` : connection?.auth === "profile" ? `the AWS profile “${connection.profile}”` : `the keys of ${connection?.context}`;
  const when = candidate.reason === "rejected" ? "were rejected by AWS" : expiredText(credset);
  const affected = candidate.contexts.length ? candidate.contexts.join(", ") : "nothing yet";
  return <div className="renew-popup" role="alertdialog" aria-label="Renew AWS credentials">
    <div className="renew-head"><span className="renew-icon">⚿</span><div><strong>{candidate.reason === "rejected" ? "AWS rejected the credentials" : "AWS credentials expired"}</strong><p>{what} {when}. SSM tunnels, cluster data and the terminal for <b>{affected}</b> are paused until they are renewed.</p></div><button className="tiny-btn" onClick={later} aria-label="Remind me later">×</button></div>
    {credset && canManage ? <form onSubmit={(event) => { event.preventDefault(); run({ id: credset.id, name: credset.name, credentials: text, validForMinutes: Number(window.localStorage.getItem("kubeman-valid-for") ?? "60") || 0 }); }}>
      <textarea className="mono" rows={4} value={text} onChange={(event) => setText(event.target.value)} placeholder={'Paste new keys (export AWS_ACCESS_KEY_ID=…, a credentials block, or STS JSON)'} spellCheck={false} autoComplete="off" autoFocus />
      {error && <div className="modal-error">{error}</div>}
      <div className="renew-actions"><button type="button" className="secondary" onClick={later}>Later</button><button className="primary" disabled={busy || !text.trim()}>{busy ? "Checking with AWS…" : "Renew credentials"}</button></div>
    </form> : <div className="renew-actions">
      {connection?.auth === "keys" && canManage ? <><button className="secondary" onClick={later}>Later</button><button className="primary" onClick={() => editConnection(connection)}>Paste new keys…</button></>
        : <><span className="tile-hint">{connection?.auth === "profile" ? "Refresh that profile on the KubeMan server (for example aws sso login), then Test the connection." : "Ask someone who can manage AWS credentials to renew them."}</span><button className="secondary" onClick={later}>OK</button></>}
    </div>}
  </div>;
}

function credsetLabel(item: Credset) {
  const state = credsetState(item);
  return `${item.name} — ${state.label}${state.expiry ? `, ${state.expiry}` : ""}`;
}

const VALID_FOR = [["0", "Unknown"], ["60", "1 hour"], ["240", "4 hours"], ["480", "8 hours"], ["720", "12 hours"]] as const;

function ValidForField() {
  const [value, setValue] = useState(() => { try { return window.localStorage.getItem("kubeman-valid-for") ?? "60"; } catch { return "60"; } });
  return <Field label="Valid for (temporary credentials)"><select name="validFor" value={value} onChange={(event) => { setValue(event.target.value); try { window.localStorage.setItem("kubeman-valid-for", event.target.value); } catch { /* Storage unavailable. */ } }}>{VALID_FOR.map(([minutes, label]) => <option key={minutes} value={minutes}>{label}</option>)}</select><small className="field-hint">AWS does not report how long temporary keys last. Pasted JSON with <code>Expiration</code> (from <code>sts assume-role</code> or <code>configure export-credentials</code>) gives the exact time; otherwise this sets an estimate — SSO sessions default to 1 hour.</small></Field>;
}

function CredsetSummary({ credset }: { credset?: Credset }) {
  if (!credset) return null;
  const state = credsetState(credset);
  return <div className={`credset-summary ${state.tone}`}><b>{state.label}</b><span>{iamLabel(credset.identityArn)} · {credset.accountId} · key …{credset.accessKeyTail}{state.expiry ? ` · ${state.expiry}` : ""} · pasted {span(credset.updatedAt)} ago</span></div>;
}

function CredsetModal({ existing, close, saved }: { existing: Credset | null; close: () => void; saved: (result: { credential: Credset; refreshed: string[] }) => Promise<void> }) {
  const { busy, error, run } = useSubmit(async (body: Record<string, unknown>) => saved(await api<{ credential: Credset; refreshed: string[] }>("/_km/aws/credentials", { method: "POST", body })));
  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    run({ id: existing?.id ?? "", name: String(form.get("name") ?? existing?.name ?? "").trim(), credentials: String(form.get("credentials") ?? ""), validForMinutes: Number(form.get("validFor")) || 0 });
  }
  return <ModalShell title={existing ? `Paste new credentials for “${existing.name}”` : "Add AWS credentials"} description={existing ? `Replaces the keys everywhere they are used${existing.usedBy.length ? ` (${existing.usedBy.join(", ")})` : ""}; tunnels reconnect at once.` : "Saved under a name and picked by connections, SSM tunnels and discovery."} busy={busy} busyLabel="Checking with AWS…" submitLabel={existing ? "Replace credentials" : "Save credentials"} error={error} close={close} onSubmit={handleSubmit}>
    {existing ? <CredsetSummary credset={existing} /> : <Field label="Name"><input name="name" required placeholder="e.g. prod-admin (SSO)" autoComplete="off" /></Field>}
    <Field label="Paste AWS credentials"><textarea name="credentials" rows={6} required placeholder={CREDENTIALS_PLACEHOLDER} spellCheck={false} autoComplete="off" className="mono" autoFocus={Boolean(existing)} /></Field>
    <ValidForField />
  </ModalShell>;
}

function CredentialsPanel({ credsets, canManage, onAdd, onUpdate, onCheck, onDelete }: { credsets: Credset[]; canManage: boolean; onAdd: () => void; onUpdate: (item: Credset) => void; onCheck: (item: Credset) => void; onDelete: (item: Credset) => void }) {
  const failing = credsets.filter((item) => credsetState(item).tone === "bad").length;
  return <details className="admin-card admin-fold" open><summary><div><strong>AWS credentials</strong><span>Named sets of AWS keys, shared by cluster connections, SSM tunnels and discovery</span></div><b className={failing ? "bad" : ""}>{failing ? `${failing} need new keys` : credsets.length ? `${credsets.length} saved` : "None yet"}</b></summary><div className="admin-card-body">
    <div className="vault-notice"><span>⚿</span><div><strong>Paste temporary keys once</strong><p>When they expire, paste new ones here: every connection and tunnel using them picks them up immediately. Keys are kept in KubeMan&apos;s private volume and never shown again.</p></div>{canManage && <button className="primary" onClick={onAdd}>+ Add credentials</button>}</div>
    {credsets.length ? <div className="connection-list">{credsets.map((item) => { const state = credsetState(item); return <div className="connection-row credset-row" key={item.id}>
      <div className="credential-icon">IAM</div>
      <div><strong>{item.name}</strong><span title={item.identityArn}>{iamLabel(item.identityArn)} · account {item.accountId} · key …{item.accessKeyTail}{item.temporary ? " · temporary" : ""}</span><small>Pasted {span(item.updatedAt)} ago{item.usedBy.length ? ` · used by ${item.usedBy.join(", ")}` : " · not used yet"}</small></div>
      <div className="connection-route"><span className={`tunnel-badge ${state.tone === "ok" ? "connected" : state.tone === "bad" ? "down" : state.tone === "warn" ? "" : "direct"}`}><i />{state.label}</span>{state.expiry && <small>{state.expiry}</small>}{item.message && state.tone !== "ok" && <small className="tunnel-error" title={item.message}>{item.message}</small>}</div>
      <div className="connection-actions">{canManage && <button className={state.tone === "bad" || state.tone === "warn" ? "primary" : "secondary"} onClick={() => onUpdate(item)}>Paste new</button>}<button className="secondary" onClick={() => onCheck(item)}>Check</button>{canManage && <button className="secondary danger" onClick={() => onDelete(item)}>Delete</button>}</div>
    </div>; })}</div> : <div className="connection-empty">No saved credentials yet. Add some here, or choose “New credentials” when you get a kubeconfig.</div>}
  </div></details>;
}

type KubeconfigView = { context: string; yaml: string; server: string; tlsServerName: string; endpoint: string; tunnel: { mode: TunnelMode; port?: number }; updatedAt: string; file: string };

/** The generated kubeconfig for one connection, and how kubectl uses it. */
function KubeconfigModal({ context, canRefresh, close, refreshed }: { context: string; canRefresh: boolean; close: () => void; refreshed: (message: string) => void }) {
  const [revision, setRevision] = useState(0);
  const view = useClusterData<KubeconfigView>(`/_km/aws/connections/kubeconfig?context=${encodeURIComponent(context)}&r=${revision}`, 0, 0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function reread() {
    setBusy(true); setMessage("");
    try {
      const result = await api<{ changed: string[] }>("/_km/aws/connections/refresh", { method: "POST", body: { context } });
      const text = result.changed.length ? `Updated from AWS: ${result.changed.join(", ")}` : "Read from AWS again — nothing changed";
      setMessage(text); setRevision((value) => value + 1); refreshed(`${context}: ${text}`);
    } catch (failure) { setMessage(failure instanceof Error ? failure.message : "Refresh failed"); }
    finally { setBusy(false); }
  }
  const data = view.data;
  const host = data ? new URL(data.endpoint).hostname : "";
  return <div className="modal-backdrop" onMouseDown={(event) => event.target === event.currentTarget && close()}><div className="modal modal-wide" role="dialog" aria-modal="true" aria-label={`Kubeconfig for ${context}`}>
    <div className="modal-head"><div><h2>Kubeconfig · {context}</h2><p>Generated by KubeMan and used by the terminal and the tiles. The CA certificate is shortened here.</p></div><button type="button" className="close" onClick={close} aria-label="Close">×</button></div>
    <div className="modal-body modal-scroll">
      {!data ? (view.error ? <div className="modal-error">{view.error}</div> : <div className="tile-state small"><i className="tile-spinner" /></div>) : <>
        <ul className="kubeconfig-facts">
          <li><b>kubectl connects to</b><span><code>{data.server}</code>{data.tunnel.mode !== "none" ? ` — the ${data.tunnel.mode.toUpperCase()} tunnel's port inside KubeMan, forwarding to ${host}:443` : " — the EKS endpoint directly"}</span></li>
          {data.tlsServerName && <li><b>Certificate checked for</b><span><code>{data.tlsServerName}</code> (the real EKS endpoint, so TLS still verifies through the tunnel)</span></li>}
          <li><b>Sign-in</b><span>Each kubectl run calls <code>aws eks get-token</code> for a fresh token (valid about 15 minutes). The kubeconfig itself does not change between calls.</span></li>
          <li><b>When to re-read</b><span>Only if the cluster changed in AWS (recreated, endpoint access switched, certificate rotated). Expired keys are fixed in AWS credentials, not here.</span></li>
        </ul>
        <pre className="kubeconfig-yaml">{data.yaml}</pre>
        {message && <div className="credset-summary"><span>{message}</span></div>}
      </>}
    </div>
    <div className="modal-foot"><button type="button" className="secondary" onClick={() => { if (data) navigator.clipboard?.writeText(data.yaml).catch(() => undefined); }} disabled={!data}>Copy</button>{canRefresh && <button type="button" className="secondary" onClick={reread} disabled={busy || !data}>{busy ? "Reading from AWS…" : "Re-read from AWS"}</button>}<button type="button" className="primary" onClick={close}>Done</button></div>
  </div></div>;
}

type AccessInfo = {
  context: string; clusterName: string; region: string; callerArn: string; principalArn: string; awsAuthArn: string;
  authenticationMode: string; accessEntry: boolean | null; policies: { policy: string; scope: string; namespaces: string[] }[];
  notes: string[]; commands: string[]; awsAuth: string; policyOptions: { key: string; name: string; description: string }[];
};

const AUTH_MODES: Record<string, string> = {
  API: "EKS access entries only",
  API_AND_CONFIG_MAP: "EKS access entries and the aws-auth ConfigMap",
  CONFIG_MAP: "the aws-auth ConfigMap only",
};

/** Who a connection signs in as, whether the cluster maps it, and granting access. */
function AccessModal({ context, credsets, canGrant, close, granted }: { context: string; credsets: Credset[]; canGrant: boolean; close: () => void; granted: (message: string) => void }) {
  const [revision, setRevision] = useState(0);
  const view = useClusterData<AccessInfo>(`/_km/aws/connections/access?context=${encodeURIComponent(context)}&r=${revision}`, 0, 0);
  const [policy, setPolicy] = useState("view");
  const [actor, setActor] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const info = view.data;
  async function grant() {
    setBusy(true); setMessage(null);
    try {
      const result = await api<{ policy: string; createdEntry: boolean }>("/_km/aws/connections/grant", { method: "POST", body: { context, policy, credentialId: actor } });
      const text = `${result.createdEntry ? "Access entry created and " : ""}${result.policy} associated cluster-wide. EKS can take a few seconds to apply it.`;
      setMessage({ ok: true, text }); setRevision((value) => value + 1); granted(`${context}: ${text}`);
    } catch (failure) { setMessage({ ok: false, text: failure instanceof Error ? failure.message : "Granting access failed" }); }
    finally { setBusy(false); }
  }
  const copy = (text: string) => navigator.clipboard?.writeText(text).catch(() => undefined);
  const configMapOnly = info?.authenticationMode === "CONFIG_MAP";
  return <div className="modal-backdrop" onMouseDown={(event) => event.target === event.currentTarget && close()}><div className="modal modal-wide" role="dialog" aria-modal="true" aria-label={`Cluster access for ${context}`}>
    <div className="modal-head"><div><h2>Cluster access · {context}</h2><p>AWS signs KubeMan in; the cluster then decides what that IAM identity may do. A 401 means the cluster has no mapping for it.</p></div><button type="button" className="close" onClick={close} aria-label="Close">×</button></div>
    <div className="modal-body modal-scroll">
      {!info ? (view.error ? <div className="modal-error">{view.error}</div> : <div className="tile-state small"><i className="tile-spinner" /><p>Asking AWS…</p></div>) : <>
        <ul className="kubeconfig-facts">
          <li><b>Signs in as</b><span><code>{info.callerArn}</code></span></li>
          <li><b>Mapped through</b><span><code>{info.principalArn}</code>{info.awsAuthArn !== info.principalArn && <> (in aws-auth: <code>{info.awsAuthArn}</code>)</>}</span></li>
          <li><b>Cluster reads</b><span>{AUTH_MODES[info.authenticationMode] ?? (info.authenticationMode || "unknown")}</span></li>
          <li><b>Access entry</b><span>{info.accessEntry === null ? (configMapOnly ? "Not used by this cluster" : "Unknown (see note below)") : info.accessEntry ? (info.policies.length ? info.policies.map((item) => `${item.policy} (${item.scope}${item.namespaces.length ? `: ${item.namespaces.join(", ")}` : ""})`).join(", ") : "Exists, but no access policy is associated — the identity can sign in but see nothing") : <span className="status-bad">None — this is why the cluster answers 401</span>}</span></li>
        </ul>
        {info.notes.map((note) => <p className="field-note" key={note}>{note}</p>)}
        {canGrant && !configMapOnly && <div className="access-grant">
          <h3>Grant access from here</h3>
          <label>Access policy<select value={policy} onChange={(event) => setPolicy(event.target.value)}>{info.policyOptions.map((item) => <option key={item.key} value={item.key}>{item.name} — {item.description}</option>)}</select></label>
          <label>Make the AWS calls as<select value={actor} onChange={(event) => setActor(event.target.value)}><option value="">This connection’s own identity</option>{credsets.map((item) => <option key={item.id} value={item.id} disabled={item.status === "expired" || item.status === "invalid"}>{item.name}{item.status === "expired" ? " (expired)" : item.status === "invalid" ? " (rejected)" : ""}</option>)}</select></label>
          <p className="field-note">Needs the IAM permissions <code>eks:CreateAccessEntry</code> and <code>eks:AssociateAccessPolicy</code> on this cluster (not Kubernetes permissions). If the connection’s identity lacks them, pick saved admin credentials.</p>
          <button type="button" className="primary" onClick={grant} disabled={busy}>{busy ? "Granting…" : "Grant access"}</button>
        </div>}
        {message && <div className={message.ok ? "credset-summary" : "modal-error"}><span>{message.text}</span></div>}
        <div className="access-manual">
          <h3>{configMapOnly ? "This cluster only reads aws-auth" : "Or run it yourself"}</h3>
          {configMapOnly && <p className="field-note">Either switch the cluster to access entries (the first command; one-way, aws-auth keeps working), or add the aws-auth mapping below.</p>}
          <pre className="kubeconfig-yaml">{info.commands.join("\n")}</pre>
          <button type="button" className="secondary" onClick={() => copy(info.commands.join("\n"))}>Copy commands</button>
          <p className="field-note">aws-auth alternative (needs someone who can already edit the cluster):</p>
          <pre className="kubeconfig-yaml">{info.awsAuth}</pre>
          <button type="button" className="secondary" onClick={() => copy(info.awsAuth)}>Copy aws-auth snippet</button>
        </div>
      </>}
    </div>
    <div className="modal-foot"><button type="button" className="secondary" onClick={() => setRevision((value) => value + 1)} disabled={view.refreshing}>Check again</button><button type="button" className="primary" onClick={close}>Done</button></div>
  </div></div>;
}

function ModalShell({ title, description, busy, busyLabel, submitLabel, error, close, onSubmit, formRef, children }: { title: string; description: string; busy: boolean; busyLabel: string; submitLabel: string; error: string; close: () => void; onSubmit: (event: FormEvent<HTMLFormElement>) => void; formRef?: RefObject<HTMLFormElement | null>; children: React.ReactNode }) {
  return <div className="modal-backdrop" onMouseDown={(event) => event.target === event.currentTarget && !busy && close()}><form ref={formRef} className="modal modal-wide" role="dialog" aria-modal="true" aria-label={title} onSubmit={onSubmit}><div className="modal-head"><div><h2>{title}</h2><p>{description}</p></div><button type="button" className="close" onClick={close} aria-label="Close">×</button></div><div className="modal-body modal-scroll">{children}{error && <div className="modal-error" role="alert">{error}</div>}</div><div className="modal-foot"><button type="button" className="secondary" onClick={close} disabled={busy}>Cancel</button><button type="submit" className="primary" disabled={busy}>{busy ? busyLabel : submitLabel}</button></div></form></div>;
}

function useSubmit<T>(submit: (input: T) => Promise<void>) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function run(input: T) {
    setBusy(true); setError("");
    try { await submit(input); } catch (failure) { setError(failure instanceof Error ? failure.message : "Request failed"); setBusy(false); }
  }
  return { busy, error, setError, run };
}

function DiscoveryModal({ credsets, close, submit }: { credsets: Credset[]; close: () => void; submit: (input: AwsCredentialInput) => Promise<void> }) {
  const { busy, error, run } = useSubmit(submit);
  const [credentialId, setCredentialId] = useState("");
  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    run({ profile: String(form.get("profile") ?? ""), region: String(form.get("region") ?? "us-east-1"), roleArn: String(form.get("roleArn") ?? ""), credentials: credentialId ? "" : String(form.get("credentials") ?? ""), credentialId });
  }
  return <ModalShell title="Connect AWS & discover clusters" description="Validate AWS access, discover EKS clusters, and save their infrastructure and assigned role." busy={busy} busyLabel="Discovering AWS…" submitLabel="Connect & discover clusters" error={error} close={close} onSubmit={handleSubmit}>
    <div className="discovery-note"><strong>Use a mounted profile or paste temporary credentials</strong><span>Leave credentials empty to use the profile. Pasted keys are used only for this discovery and are not saved. To use a cluster with kubectl, choose <b>Get kubeconfig</b> on it afterwards.</span></div>
    <div className="field-grid"><Field label="Mounted AWS profile"><input name="profile" defaultValue="default" placeholder="default" autoComplete="off"/></Field><Field label="Region"><input name="region" defaultValue="us-east-1" placeholder="us-east-1 or all" autoComplete="off"/></Field></div>
    <Field label="Assume role ARN (optional)"><input name="roleArn" placeholder="arn:aws:iam::123456789012:role/KubeMan" autoComplete="off"/></Field>
    {credsets.length > 0 && <Field label="Saved credentials (optional)"><select value={credentialId} onChange={(event) => setCredentialId(event.target.value)}><option value="">— profile above, or paste below —</option>{credsets.map((item) => <option key={item.id} value={item.id}>{credsetLabel(item)}</option>)}</select></Field>}
    {!credentialId && <Field label="Credentials (optional)"><textarea name="credentials" rows={5} placeholder={CREDENTIALS_PLACEHOLDER} spellCheck={false} autoComplete="off" className="mono"/></Field>}
  </ModalShell>;
}

function ConnectionModal({ draft, clusters, credsets, close, submit }: { draft: ConnectionDraft; clusters: AwsCluster[]; credsets: Credset[]; close: () => void; submit: (input: ConnectionInput & { newCredentials?: { name: string; credentials: string; validForMinutes: number } }) => Promise<void> }) {
  const existing = draft.existing;
  const { busy, error, run } = useSubmit(submit);
  // Identity: a saved credential set (default when any exist), a mounted profile, or
  // (older connections only) keys pasted into this one connection.
  const [auth, setAuth] = useState<"credentials" | "profile" | "keys">(existing?.auth ?? (credsets.length ? "credentials" : "profile"));
  const [credentialId, setCredentialId] = useState(existing?.credentialId || credsets.find((item) => item.status === "ok")?.id || credsets[0]?.id || "new");
  const [mode, setMode] = useState<TunnelMode>(existing?.tunnel.mode ?? "none");
  const [clusterName, setClusterName] = useState(existing?.clusterName ?? draft.clusterName ?? "");
  const discovered = clusters.find((item) => item.name === clusterName);
  const privateEndpoint = discovered ? !discovered.endpointPublicAccess : existing ? !existing.endpointPublicAccess : false;
  const formRef = useRef<HTMLFormElement>(null);
  // SSM instance picker.
  const [target, setTarget] = useState(existing?.tunnel.target ?? "");
  const [targetName, setTargetName] = useState(existing?.tunnel.targetName ?? "");
  const [instanceList, setInstanceList] = useState<InstanceList | null>(null);
  const [instancesBusy, setInstancesBusy] = useState(false);
  const [instancesError, setInstancesError] = useState("");
  const [instanceFilter, setInstanceFilter] = useState("");

  /** Identity + cluster fields as they are in the form right now. */
  function identityFields() {
    const form = new FormData(formRef.current ?? undefined);
    const value = (name: string) => String(form.get(name) ?? "").trim();
    const newSet = auth === "credentials" && credentialId === "new";
    return {
      clusterName: value("clusterName"), region: value("region"), context: existing?.context ?? value("context"),
      profile: auth === "profile" ? value("profile") : "",
      // A new set is saved on submit; until then its keys are used directly (listing instances).
      credentials: auth === "keys" || newSet ? String(form.get("credentials") ?? "") : "",
      credentialId: auth === "credentials" && !newSet ? credentialId : "",
      roleArn: value("roleArn"),
    };
  }

  async function findInstances() {
    const fields = identityFields();
    if (!fields.clusterName || !fields.region) { setInstancesError("Enter the cluster name and region first."); return; }
    setInstancesBusy(true); setInstancesError("");
    try {
      const result = await api<InstanceList>("/_km/aws/connections/instances", { method: "POST", body: fields });
      setInstanceList(result);
      const pinned = result.instances.find((item) => item.pinned);
      // Preselect the pinned bastion, or the only good candidate.
      const candidates = result.instances.filter((item) => item.inClusterVpc && item.ssm !== "none" && item.ssm !== "offline");
      const pick = !target ? pinned ?? (candidates.length === 1 ? candidates[0] : undefined) : undefined;
      if (pick) { setTarget(pick.instanceId); setTargetName(pick.name); }
    } catch (failure) {
      setInstancesError(failure instanceof Error ? failure.message : "Could not list instances");
    } finally { setInstancesBusy(false); }
  }

  function chooseMode(value: TunnelMode) {
    setMode(value);
    if (value === "ssm" && !instanceList && !instancesBusy) findInstances();
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const value = (name: string) => String(form.get(name) ?? "").trim();
    const fields = identityFields();
    const newSet = auth === "credentials" && credentialId === "new";
    run({
      ...fields,
      newCredentials: newSet ? { name: value("credentialName"), credentials: fields.credentials, validForMinutes: Number(value("validFor")) || 0 } : undefined,
      tunnel: mode === "ssm" ? { mode, target: target.trim(), targetName: instanceList?.instances.find((item) => item.instanceId === target.trim())?.name ?? (target.trim() === existing?.tunnel.target ? targetName : "") }
        : mode === "ssh" ? { mode, host: value("host"), sshPort: value("sshPort"), user: value("sshUser"), privateKey: String(form.get("privateKey") ?? "") }
          : { mode },
    });
  }
  return <ModalShell title={existing ? `Edit ${existing.context}` : "Get kubeconfig"} description="Create a kubeconfig context for an EKS cluster that authenticates with AWS IAM (aws eks get-token), optionally through a tunnel to a private API endpoint." busy={busy} busyLabel="Checking AWS & cluster…" submitLabel={existing ? "Save changes" : "Get kubeconfig"} error={error} close={close} onSubmit={handleSubmit} formRef={formRef}>
    <div className="field-grid"><Field label="EKS cluster name"><input name="clusterName" required value={clusterName} onChange={(event) => setClusterName(event.target.value)} list="kubeman-discovered-clusters" placeholder="production" autoComplete="off" readOnly={Boolean(existing)}/><datalist id="kubeman-discovered-clusters">{clusters.map((item) => <option key={`${item.region}:${item.name}`} value={item.name}>{item.region}</option>)}</datalist></Field><Field label="Region"><input name="region" required key={discovered?.region ?? "region"} defaultValue={existing?.region ?? draft.region ?? discovered?.region ?? ""} placeholder="eu-central-1" autoComplete="off" readOnly={Boolean(existing)}/></Field></div>
    {!existing && <Field label="Context name (optional)"><input name="context" placeholder={clusterName || "defaults to the cluster name"} autoComplete="off"/></Field>}
    <fieldset className="choice-set"><legend>AWS identity for IAM authentication</legend>
      <div className="segmented wide" role="radiogroup" aria-label="AWS identity">{([["credentials", "Saved credentials"], ["profile", "Mounted profile"], ...(existing?.auth === "keys" ? [["keys", "This connection only"] as const] : [])] as const).map(([value, label]) => <button type="button" role="radio" aria-checked={auth === value} key={value} className={auth === value ? "active" : ""} onClick={() => setAuth(value)}>{label}</button>)}</div>
      {auth === "credentials" && <>
        <Field label="Credentials"><select value={credentialId} onChange={(event) => setCredentialId(event.target.value)}>{credsets.map((item) => <option key={item.id} value={item.id}>{credsetLabel(item)}</option>)}<option value="new">＋ New credentials…</option></select></Field>
        {credentialId === "new" ? <>
          <Field label="Name"><input name="credentialName" required placeholder="e.g. prod-admin (SSO)" autoComplete="off" /></Field>
          <Field label="Paste AWS credentials"><textarea name="credentials" rows={5} required placeholder={CREDENTIALS_PLACEHOLDER} spellCheck={false} autoComplete="off" className="mono"/></Field>
          <ValidForField />
          <small className="field-hint">Saved once under this name and shared by every connection and SSM tunnel that picks it. When they expire, paste new ones in one place (Administration → AWS credentials).</small>
        </> : <CredsetSummary credset={credsets.find((item) => item.id === credentialId)} />}
      </>}
      {auth === "profile" && <Field label="AWS profile"><input name="profile" defaultValue={existing?.profile || "default"} placeholder="default" autoComplete="off"/></Field>}
      {auth === "keys" && <Field label="Credentials (leave empty to keep the stored keys)"><textarea name="credentials" rows={5} placeholder={CREDENTIALS_PLACEHOLDER} spellCheck={false} autoComplete="off" className="mono"/><small className="field-hint">Older setup: keys stored for this connection only. Switch to saved credentials to refresh them in one place.</small></Field>}
      <Field label="Assume role ARN (optional)"><input name="roleArn" defaultValue={existing?.roleArn ?? ""} placeholder="arn:aws:iam::123456789012:role/EksAdmin" autoComplete="off"/></Field>
    </fieldset>
    <fieldset className="choice-set"><legend>Reach the API endpoint</legend>
      <div className="segmented wide" role="radiogroup" aria-label="Tunnel mode">{([["none", "Direct"], ["ssm", "SSM Session Manager"], ["ssh", "SSH bastion"]] as const).map(([value, label]) => <button type="button" role="radio" aria-checked={mode === value} key={value} className={mode === value ? "active" : ""} onClick={() => chooseMode(value)}>{label}</button>)}</div>
      {mode === "none" && <small className="field-hint">{privateEndpoint ? "⚠ This cluster's endpoint is private — use SSM or SSH unless KubeMan runs inside its VPC." : "kubectl talks to the EKS endpoint directly."}</small>}
      {mode === "ssm" && <InstancePicker list={instanceList} busy={instancesBusy} error={instancesError} filter={instanceFilter} setFilter={setInstanceFilter} target={target} choose={(item) => { setTarget(item.instanceId); setTargetName(item.name); }} refresh={findInstances}>
        <Field label="Instance ID"><input name="target" required value={target} onChange={(event) => { setTarget(event.target.value); setTargetName(""); }} placeholder="i-0123456789abcdef0" autoComplete="off" className="mono"/></Field>
        <small className="field-hint">The chosen instance is pinned as this VPC&apos;s bastion and offered first next time. The identity above needs <code>ec2:DescribeInstances</code> to list, and <code>ssm:StartSession</code> on the instance and the <code>AWS-StartPortForwardingSessionToRemoteHost</code> document to connect; the instance must reach the endpoint on 443.</small>
      </InstancePicker>}
      {mode === "ssh" && <><div className="field-grid three"><Field label="Host or IP"><input name="host" required defaultValue={existing?.tunnel.host ?? ""} placeholder="10.0.1.20 or bastion.example.com" autoComplete="off"/></Field><Field label="User"><input name="sshUser" defaultValue={existing?.tunnel.user ?? "ec2-user"} autoComplete="off"/></Field><Field label="Port"><input name="sshPort" defaultValue={String(existing?.tunnel.sshPort ?? 22)} inputMode="numeric" autoComplete="off"/></Field></div><Field label={existing?.tunnel.mode === "ssh" ? "Private key (leave empty to keep the stored key)" : "Private key"}><textarea name="privateKey" rows={5} required={existing?.tunnel.mode !== "ssh"} placeholder={"-----BEGIN OPENSSH PRIVATE KEY-----\n…\n-----END OPENSSH PRIVATE KEY-----"} spellCheck={false} autoComplete="off" className="mono"/></Field><small className="field-hint">Unencrypted key, stored owner-only. The host key is pinned on first connect.</small></>}
    </fieldset>
  </ModalShell>;
}

const SSM_LABELS: Record<Ec2Instance["ssm"], string> = { online: "SSM online", offline: "SSM offline", none: "no SSM agent", unknown: "SSM status unknown" };

function InstancePicker({ list, busy, error, filter, setFilter, target, choose, refresh, children }: { list: InstanceList | null; busy: boolean; error: string; filter: string; setFilter: (value: string) => void; target: string; choose: (item: Ec2Instance) => void; refresh: () => void; children: React.ReactNode }) {
  const query = filter.trim().toLowerCase();
  const shown = (list?.instances ?? []).filter((item) => !query || [item.name, item.instanceId, item.privateIp, item.vpcId].some((text) => text.toLowerCase().includes(query)));
  return <div className="instance-picker">
    <div className="instance-picker-head"><strong>Running instances</strong>{list && <small>{list.instances.length} found{list.vpcId ? ` · cluster VPC ${list.vpcId}` : ""}</small>}<button type="button" className="secondary" onClick={refresh} disabled={busy}>{busy ? "Loading…" : list ? "Refresh" : "Find instances"}</button></div>
    {error && <div className="instance-picker-error">{error}</div>}
    {list?.clusterError && <small className="field-hint">⚠ {list.clusterError} — showing instances from every VPC.</small>}
    {list && list.instances.length > 6 && <input className="instance-filter" value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="Filter by name, ID, IP or VPC" aria-label="Filter instances" autoComplete="off" />}
    {list && (shown.length ? <div className="instance-list" role="radiogroup" aria-label="SSM instance">{shown.map((item) => <button type="button" role="radio" aria-checked={target === item.instanceId} key={item.instanceId} className={`instance-option ${target === item.instanceId ? "active" : ""} ${item.inClusterVpc ? "" : "other-vpc"}`} onClick={() => choose(item)}>
      <span className="instance-main"><strong>{item.name || "(no Name tag)"}</strong><small>{item.instanceId} · {item.privateIp || "no IP"} · {item.availabilityZone} · {item.instanceType}</small></span>
      <span className="instance-badges">{item.pinned && <em className="pinned">📌 Bastion</em>}<em className={`ssm-${item.ssm}`}>{SSM_LABELS[item.ssm]}</em>{!item.inClusterVpc && <em className="vpc">other VPC</em>}</span>
    </button>)}</div> : <div className="connection-empty">{list.instances.length ? "No instance matches the filter." : "No running instances in this region."}</div>)}
    {children}
  </div>;
}

function TunnelBadge({ status, mode }: { status?: TunnelStatus; mode: TunnelMode }) {
  const state = status?.state ?? "unknown";
  const label = state === "up" ? "connected" : state === "down" || state === "error" ? "down" : state === "stopped" ? "stopped" : "connecting";
  return <span className={`tunnel-badge ${label}`} title={status?.message || undefined}><i />{mode.toUpperCase()} {label}</span>;
}

function ConnectionsPanel({ connections, results, canManage, onKubeconfig, onAccess, onAdd, onEdit, onRemove, onTest }: { connections: ClusterConnection[]; results: Record<string, TestResult>; canManage: boolean; onKubeconfig: (context: string) => void; onAccess: (context: string) => void; onAdd: () => void; onEdit: (item: ClusterConnection) => void; onRemove: (item: ClusterConnection) => void; onTest: (item: ClusterConnection) => void }) {
  return <details className="admin-card admin-fold" open><summary><div><strong>Cluster connections</strong><span>Kubeconfig contexts with AWS IAM authentication, direct or through SSM / SSH tunnels</span></div><b>{connections.length ? `${connections.length} context${connections.length === 1 ? "" : "s"}` : "None yet"}</b></summary><div className="admin-card-body">
    <div className="vault-notice"><span>⎈</span><div><strong>Used by the terminal and every kubectl call</strong><p>Each connection becomes a kubeconfig context named after it. Pick it in the cluster selector to switch the terminal.</p></div>{canManage && <button className="primary" onClick={onAdd}>+ Get kubeconfig</button>}</div>
    {connections.length ? <div className="connection-list">{connections.map((item) => <div className="connection-row" key={item.context}>
      <div className="credential-icon">K8s</div>
      <div><strong>{item.context}</strong><span>{item.clusterName} · {item.region} · Kubernetes {item.version || "—"} · {item.endpointPublicAccess ? "public" : "private"} endpoint</span><small title={item.identityArn}>IAM: {item.auth === "credentials" ? <>saved credentials “{item.credentialName}”{item.credentialStatus && item.credentialStatus !== "ok" && item.credentialStatus !== "unknown" ? <em className="cred-flag"> {item.credentialStatus}</em> : null}</> : item.auth === "keys" ? "pasted credentials (this connection only)" : `profile ${item.profile}`}{item.roleArn ? ` → ${iamLabel(item.roleArn)}` : ""}</small></div>
      <div className="connection-route">{item.tunnel.mode === "none" ? <span className="tunnel-badge direct"><i />Direct</span> : <><TunnelBadge status={item.tunnelStatus} mode={item.tunnel.mode} /><small>{item.tunnel.mode === "ssm" ? (item.tunnel.targetName ? `📌 ${item.tunnel.targetName} · ${item.tunnel.target}` : item.tunnel.target) : `${item.tunnel.user}@${item.tunnel.host}${item.tunnel.sshPort && item.tunnel.sshPort !== 22 ? `:${item.tunnel.sshPort}` : ""}`}</small>{item.tunnelStatus?.message && item.tunnelStatus.state !== "up" && <small className="tunnel-error" title={item.tunnelStatus.message}>{item.tunnelStatus.message}</small>}</>}</div>
      <div className="connection-actions"><button className="secondary" onClick={() => onTest(item)} disabled={results[item.context]?.running}>{results[item.context]?.running ? "Testing…" : "Test"}</button><button className="secondary" onClick={() => onKubeconfig(item.context)}>Kubeconfig</button><button className="secondary" onClick={() => onAccess(item.context)}>Access</button>{canManage && <><button className="secondary" onClick={() => onEdit(item)}>Edit</button><button className="secondary danger" onClick={() => onRemove(item)}>Remove</button></>}</div>
      {results[item.context] && !results[item.context].running && <ol className="test-steps">{results[item.context].steps.map((entry) => <li key={entry.step} className={entry.ok ? "ok" : entry.required ? "fail" : "warn"}><b>{entry.ok ? "✓" : entry.required ? "✗" : "!"} {entry.step}</b><span>{entry.detail}</span></li>)}</ol>}
    </div>)}</div> : <div className="connection-empty">No kubeconfig contexts yet. {canManage ? "Use “Get kubeconfig” here or on a discovered cluster." : "Ask an administrator to add one."} The terminal still uses the mounted ~/.kube/config.</div>}
  </div></details>;
}

function Field({ label, children }: { label: string; children: React.ReactNode }) { return <div className="field"><label>{label}</label>{children}</div>; }
/** Short name for an IAM ARN: the role of an assumed-role session, else the last path segment. */
function iamLabel(arn: string) {
  if (!arn) return "unknown";
  const path = arn.split(":").pop() ?? arn;
  const parts = path.split("/");
  return parts[0] === "assumed-role" && parts[1] ? parts[1] : parts[parts.length - 1];
}
function initials(name: string) { return name.split(" ").map((part) => part[0]).join("").slice(0, 2); }
