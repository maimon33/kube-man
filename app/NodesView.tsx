"use client";

import { useMemo, useState } from "react";

import { api } from "./api";
import { bytes } from "./AuditAdmin";
import { ago, useClusterData } from "./clusterData";
import { type ObjectRef } from "./ClusterViews";

type Issue = { level: "error" | "warning" | "info"; title: string; detail: string };
type Resource = { allocatable: number; capacity?: number; requested: number; limits?: number; used: number | null; available?: number | null };
export type NodeRow = {
  name: string; createdAt: string; ready: boolean; unschedulable: boolean; roles: string[];
  group: { kind: string; name: string }; capacityType: string; instanceType: string; zone: string; region: string; instanceId: string;
  internalIP: string; externalIP: string; hostname: string; kubelet: string; os: string; kernel: string; runtime: string; arch: string; taints: string[];
  cpu: Resource; memory: Resource; pods: { allocatable: number; running: number }; gpu: number;
  disk: { capacity: number; used: number; available: number; inodes: number; inodesFree: number } | null;
  imageDisk: { capacity: number; used: number } | null;
  network: { rxBytes: number; txBytes: number; rxRate: number | null; txRate: number | null } | null;
  pids: { max: number; running: number } | null; images: number;
  conditions: { type: string; status: string; reason: string; message: string; since: string }[];
  percent: Record<"cpuRequested" | "memRequested" | "cpuUsed" | "memUsed" | "pods" | "disk" | "pids", number | null>;
  issues: Issue[]; healthy: boolean;
};
type NodesData = {
  summary: {
    nodes: number; ready: number; cordoned: number; spot: number; issues: number; controlPlane: string;
    cpu: { allocatable: number; requested: number; used: number | null }; memory: { allocatable: number; requested: number; used: number | null };
    pods: { allocatable: number; running: number }; zones: Record<string, number>; instanceTypes: Record<string, number>; versions: Record<string, number>;
    groups: { kind: string; name: string; nodes: number; ready: number; spot: number; instanceTypes: string[]; cpuAllocatable: number; cpuRequested: number; memAllocatable: number; memRequested: number }[];
  };
  nodes: NodeRow[]; metrics: boolean; kubeletStats: boolean; statsLimited: boolean; warnings: string[]; fetchedAt: string;
};
type PodOnNode = { name: string; namespace: string; createdAt: string; phase: string; ready: string; restarts: number; ownerKind: string; owner: string; daemonSet: boolean; cpuRequest: number; memRequest: number; cpuLimit: number; memLimit: number; cpuUsed: number | null; memUsed: number | null };
type NodeDetail = NodeRow & {
  podList: PodOnNode[]; events: { type: string; reason: string; message: string; count: number; time: string }[];
  labels: Record<string, string>; annotations: Record<string, string>; topImages: { name: string; bytes: number }[];
  history: { time: string; user: string; action: string; ok: boolean; result: string }[];
};

const cores = (millis: number | null) => millis === null ? "—" : millis >= 10000 ? `${(millis / 1000).toFixed(0)}` : `${(millis / 1000).toFixed(2).replace(/\.?0+$/, "")}`;
const rate = (value: number | null | undefined) => value === null || value === undefined ? "—" : `${bytes(value)}/s`;
const pct = (value: number | null) => value === null ? "—" : `${Math.round(value)}%`;

/** Used (solid) and requested (outline) against allocatable. */
function Meter({ used, requested, total, label }: { used: number | null; requested: number; total: number; label: string }) {
  const usedShare = total && used !== null ? Math.min(100, (used / total) * 100) : 0;
  const requestedShare = total ? Math.min(100, (requested / total) * 100) : 0;
  const tone = Math.max(usedShare, requestedShare) >= 95 ? "bad" : Math.max(usedShare, requestedShare) >= 80 ? "warn" : "";
  return <span className={`meter ${tone}`} title={label}><i className="meter-requested" style={{ width: `${requestedShare}%` }} /><i className="meter-used" style={{ width: `${usedShare}%` }} /></span>;
}

const GROUPINGS: [string, string][] = [["", "No grouping"], ["group", "Node group / pool"], ["zone", "Availability zone"], ["instanceType", "Instance type"], ["capacityType", "On-demand / spot"]];

function groupKey(row: NodeRow, grouping: string) {
  if (grouping === "group") return `${row.group.kind}${row.group.name ? ` · ${row.group.name}` : ""}`;
  if (grouping === "zone") return row.zone || "unknown zone";
  if (grouping === "instanceType") return row.instanceType || "unknown type";
  if (grouping === "capacityType") return row.capacityType || "unknown";
  return "";
}

export function NodesView({ context, revision, open }: { context: string; revision: number; open: (name: string) => void }) {
  const view = useClusterData<NodesData>(`/_km/k8s/nodes?context=${encodeURIComponent(context)}`, 15000, revision);
  const [grouping, setGrouping] = useState(() => { try { return window.localStorage.getItem("kubeman-node-grouping") ?? "group"; } catch { return "group"; } });
  const [filter, setFilter] = useState("");
  const data = view.data;
  const groups = useMemo(() => {
    if (!data) return [];
    const needle = filter.trim().toLowerCase();
    const rows = data.nodes.filter((row) => !needle || `${row.name} ${row.instanceType} ${row.zone} ${row.group.name} ${row.instanceId} ${row.internalIP}`.toLowerCase().includes(needle));
    const map = new Map<string, NodeRow[]>();
    rows.forEach((row) => { const key = groupKey(row, grouping); map.set(key, [...(map.get(key) ?? []), row]); });
    return [...map.entries()];
  }, [data, grouping, filter]);

  if (!data) return view.error ? <div className="tile-state error"><span className="tile-state-icon">!</span><strong>Couldn’t read nodes</strong><p>{view.error}</p></div> : <div className="tile-state"><i className="tile-spinner" /><p>Reading nodes, kubelet stats and metrics…</p></div>;
  const { summary } = data;
  return <div className="nodes-view">
    <div className="node-summary">
      <div><span>Nodes</span><strong className={summary.ready < summary.nodes ? "status-bad" : ""}>{summary.ready}/{summary.nodes}</strong><small>ready{summary.cordoned ? ` · ${summary.cordoned} cordoned` : ""}{summary.spot ? ` · ${summary.spot} spot` : ""}</small></div>
      <div><span>CPU (cores)</span><strong>{cores(summary.cpu.used)} <em>/ {cores(summary.cpu.allocatable)}</em></strong><Meter used={summary.cpu.used} requested={summary.cpu.requested} total={summary.cpu.allocatable} label="CPU: used (solid) and requested (outline) of allocatable" /><small>{pct(summary.cpu.allocatable ? summary.cpu.requested / summary.cpu.allocatable * 100 : null)} requested{summary.cpu.used !== null ? ` · ${pct(summary.cpu.used / summary.cpu.allocatable * 100)} used` : ""}</small></div>
      <div><span>Memory</span><strong>{bytes(summary.memory.used)} <em>/ {bytes(summary.memory.allocatable)}</em></strong><Meter used={summary.memory.used} requested={summary.memory.requested} total={summary.memory.allocatable} label="Memory: used (solid) and requested (outline) of allocatable" /><small>{pct(summary.memory.allocatable ? summary.memory.requested / summary.memory.allocatable * 100 : null)} requested{summary.memory.used !== null ? ` · ${pct(summary.memory.used / summary.memory.allocatable * 100)} used` : ""}</small></div>
      <div><span>Pods</span><strong>{summary.pods.running} <em>/ {summary.pods.allocatable}</em></strong><Meter used={summary.pods.running} requested={0} total={summary.pods.allocatable} label="Pods running of the pod slots" /><small>control plane {summary.controlPlane.replace(/-eks.*/, "") || "—"}</small></div>
    </div>
    <div className="node-tools">
      <select value={grouping} onChange={(event) => { setGrouping(event.target.value); try { window.localStorage.setItem("kubeman-node-grouping", event.target.value); } catch { /* Storage unavailable. */ } }} aria-label="Group nodes by">{GROUPINGS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select>
      <input className="flow-search" placeholder="Find node, type, zone, IP…" value={filter} onChange={(event) => setFilter(event.target.value)} />
      <span className="node-notes">{!data.metrics && "No metrics-server: usage comes from the kubelet only. "}{!data.kubeletStats && "Kubelet stats unavailable (needs nodes/proxy): no disk, network or PID figures. "}{data.statsLimited && "Disk/network shown for the first 40 nodes. "}live · every 15s</span>
    </div>
    <div className="node-table">
      <div className="node-row node-head"><span>Node</span><span>CPU used · req</span><span>Memory used · req</span><span>Pods</span><span>Disk</span><span>Network ↓ ↑</span><span>Age</span></div>
      {groups.map(([key, rows]) => <div key={key || "all"} className="node-group">
        {key && <div className="node-group-head"><b>{key}</b><span>{rows.filter((row) => row.ready).length}/{rows.length} ready · {[...new Set(rows.map((row) => row.instanceType).filter(Boolean))].join(", ")}</span></div>}
        {rows.map((row) => <button key={row.name} className={`node-row ${row.healthy ? "" : "bad"} ${row.unschedulable ? "cordoned" : ""}`} onClick={() => open(row.name)}>
          <span className="node-name"><i className={`dot ${row.ready ? (row.issues.some((issue) => issue.level !== "info") ? "warn" : "ok") : "bad"}`} /><span><b>{row.name}</b><small>{[row.instanceType, row.zone, row.capacityType === "spot" ? "spot" : "", row.unschedulable ? "cordoned" : "", !row.ready ? "NOT READY" : ""].filter(Boolean).join(" · ")}</small></span>{row.issues.length > 0 && <em className={`issue-count ${row.healthy ? "warn" : "bad"}`} title={row.issues.map((issue) => issue.title).join("\n")}>{row.issues.length}</em>}</span>
          <span className="node-metric"><Meter used={row.cpu.used} requested={row.cpu.requested} total={row.cpu.allocatable} label="CPU used (solid) and requested (outline)" /><small>{pct(row.percent.cpuUsed)} · {pct(row.percent.cpuRequested)}</small></span>
          <span className="node-metric"><Meter used={row.memory.used} requested={row.memory.requested} total={row.memory.allocatable} label="Memory used (solid) and requested (outline)" /><small>{pct(row.percent.memUsed)} · {pct(row.percent.memRequested)}</small></span>
          <span className="node-num">{row.pods.running}/{row.pods.allocatable}</span>
          <span className={`node-num ${(row.percent.disk ?? 0) >= 85 ? "status-bad" : ""}`}>{pct(row.percent.disk)}</span>
          <span className="node-num small">{row.network ? `${rate(row.network.rxRate)} ${rate(row.network.txRate)}` : "—"}</span>
          <span className="node-num">{ago(row.createdAt)}</span>
        </button>)}
      </div>)}
      {!groups.length && <div className="tile-state small"><p>No nodes match.</p></div>}
    </div>
    {data.warnings.length > 0 && <div className="tile-banner">Some data is hidden by Kubernetes permissions: {data.warnings[0]}</div>}
  </div>;
}

type NodeTab = "overview" | "pods" | "events" | "labels" | "history";

export function NodePanel({ context, name, canManage, close, openObject, notify }: { context: string; name: string; canManage: boolean; close: () => void; openObject: (ref: ObjectRef) => void; notify: (message: string) => void }) {
  const [revision, setRevision] = useState(0);
  const [tab, setTab] = useState<NodeTab>("overview");
  const [busy, setBusy] = useState("");
  const view = useClusterData<NodeDetail>(`/_km/k8s/node?context=${encodeURIComponent(context)}&name=${encodeURIComponent(name)}`, 15000, revision);
  const data = view.data;

  async function act(action: string, question: string) {
    if (!window.confirm(question)) return;
    setBusy(action);
    try {
      const result = await api<{ message: string }>("/_km/k8s/node-action", { method: "POST", body: { context, name, action } });
      notify(result.message || `${action} done`);
      setRevision((value) => value + 1);
    } catch (failure) { notify(failure instanceof Error ? failure.message : `${action} failed`); setRevision((value) => value + 1); }
    finally { setBusy(""); }
  }

  const region = data?.region || data?.zone.replace(/[a-z]$/, "") || "";
  return <div className="detail-backdrop" onMouseDown={(event) => event.target === event.currentTarget && close()}>
    <aside className="detail-panel" role="dialog" aria-modal="true" aria-label={`Node ${name}`}>
      <header className="detail-head">
        <div className="detail-title"><span className="kind">NODE</span><div><h2>{name}</h2><span>{data ? `${data.group.kind}${data.group.name ? ` ${data.group.name}` : ""} · ${data.instanceType || "?"} · ${data.zone || "?"}${data.capacityType ? ` · ${data.capacityType}` : ""} · up ${ago(data.createdAt)}` : "Loading…"}</span></div></div>
        <div className="detail-head-tools"><button className={`tiny-btn ${view.refreshing ? "spinning" : ""}`} title="Refresh" aria-label="Refresh" onClick={() => setRevision((value) => value + 1)}>↻</button><button className="tiny-btn" onClick={close} aria-label="Close">×</button></div>
      </header>
      {data && <div className="detail-actions">
        {canManage ? <>
          {data.unschedulable ? <button className="secondary" disabled={Boolean(busy)} onClick={() => act("uncordon", `Uncordon ${name}? New pods can be scheduled on it again.`)}>{busy === "uncordon" ? "Uncordoning…" : "Uncordon"}</button>
            : <button className="secondary" disabled={Boolean(busy)} onClick={() => act("cordon", `Cordon ${name}? Running pods stay; no new pods are scheduled here.`)}>{busy === "cordon" ? "Cordoning…" : "Cordon"}</button>}
          <button className="secondary danger" disabled={Boolean(busy)} onClick={() => act("drain", `Drain ${name}? It is cordoned and its pods (except DaemonSet pods) are evicted to other nodes, respecting PodDisruptionBudgets. Pods using emptyDir lose that data. Takes up to 2.5 minutes.`)}>{busy === "drain" ? "Draining…" : "Drain"}</button>
        </> : <span className="tile-hint">Your role can view only.</span>}
        {data.instanceId && <a className="secondary" href={`https://${region}.console.aws.amazon.com/ec2/home?region=${region}#InstanceDetails:instanceId=${data.instanceId}`} target="_blank" rel="noreferrer">EC2 console ↗</a>}
      </div>}
      <nav className="detail-tabs">{([["overview", `Overview${data?.issues.length ? ` · ${data.issues.length}` : ""}`], ["pods", `Pods${data ? ` ${data.podList.length}` : ""}`], ["events", `Events${data ? ` ${data.events.length}` : ""}`], ["labels", "Labels & taints"], ["history", "History"]] as [NodeTab, string][]).map(([id, label]) => <button key={id} className={tab === id ? "active" : ""} onClick={() => setTab(id)}>{label}</button>)}</nav>
      <div className="detail-body">
        {!data ? (view.error ? <div className="tile-state error"><span className="tile-state-icon">!</span><strong>Couldn’t load the node</strong><p>{view.error}</p></div> : <div className="tile-state"><i className="tile-spinner" /></div>)
          : tab === "overview" ? <>
            <section className="detail-section">{data.issues.length ? <ul className="insight-list">{data.issues.map((issue) => <li key={issue.title} className={issue.level}><span className={`insight-icon ${issue.level}`}>{issue.level === "error" ? "!" : issue.level === "warning" ? "▲" : "i"}</span><div><strong>{issue.title}</strong>{issue.detail && <p>{issue.detail}</p>}</div></li>)}</ul> : <div className="insights-strip ok"><span className="insight-icon ok">✓</span><span>Healthy: ready, no pressure, room left.</span></div>}</section>
            <section className="detail-section"><h3>Resources now</h3><div className="node-resources">
              <ResourceLine label="CPU" used={data.cpu.used} requested={data.cpu.requested} limits={data.cpu.limits ?? 0} total={data.cpu.allocatable} format={(value) => `${cores(value)} cores`} />
              <ResourceLine label="Memory" used={data.memory.used} requested={data.memory.requested} limits={data.memory.limits ?? 0} total={data.memory.allocatable} format={bytes} />
              <ResourceLine label="Pods" used={data.pods.running} requested={0} limits={0} total={data.pods.allocatable} format={(value) => String(value)} />
              {data.disk && <ResourceLine label="Root disk" used={data.disk.used} requested={0} limits={0} total={data.disk.capacity} format={bytes} />}
              {data.imageDisk && data.imageDisk.capacity !== data.disk?.capacity && <ResourceLine label="Image disk" used={data.imageDisk.used} requested={0} limits={0} total={data.imageDisk.capacity} format={bytes} />}
              {data.pids && <ResourceLine label="Processes" used={data.pids.running} requested={0} limits={0} total={data.pids.max} format={(value) => value.toLocaleString()} />}
            </div>
            <dl className="fact-grid">
              {data.network && <div><dt>Network now</dt><dd>↓ {rate(data.network.rxRate)} · ↑ {rate(data.network.txRate)}</dd></div>}
              {data.network && <div><dt>Network since boot</dt><dd>↓ {bytes(data.network.rxBytes)} · ↑ {bytes(data.network.txBytes)}</dd></div>}
              {data.memory.available !== null && data.memory.available !== undefined && <div><dt>Memory available (kubelet)</dt><dd>{bytes(data.memory.available)}</dd></div>}
              {data.disk && <div><dt>Inodes free</dt><dd>{data.disk.inodesFree?.toLocaleString()} of {data.disk.inodes?.toLocaleString()}</dd></div>}
              {data.gpu > 0 && <div><dt>GPUs</dt><dd>{data.gpu}</dd></div>}
              <div><dt>Images cached</dt><dd>{data.images}</dd></div>
            </dl></section>
            <section className="detail-section"><dl className="fact-grid">
              {[["Instance", data.instanceId || "—"], ["Instance type", data.instanceType], ["Capacity", data.capacityType || "—"], ["Managed by", `${data.group.kind}${data.group.name ? `: ${data.group.name}` : ""}`],
                ["Zone", data.zone], ["Internal IP", data.internalIP], ["External IP", data.externalIP || "—"], ["Kubelet", data.kubelet], ["OS", data.os], ["Kernel", data.kernel],
                ["Container runtime", data.runtime], ["Architecture", data.arch], ["Roles", data.roles.join(", ") || "—"]].map(([label, value]) => <div key={label}><dt>{label}</dt><dd title={value}>{value || "—"}</dd></div>)}
            </dl></section>
            <section className="detail-section"><h3>Conditions</h3><div className="mini-table">{data.conditions.map((item) => { const bad = item.type === "Ready" ? item.status !== "True" : item.status === "True"; return <div key={item.type} className="mini-row static" title={item.message}><span className={`dot ${bad ? "bad" : "ok"}`} /><b>{item.type}</b><span>{item.reason || item.status}</span><span>{item.since ? `${ago(item.since)}` : ""}</span><span className="condition-message">{item.message}</span></div>; })}</div></section>
            {data.topImages.length > 0 && <section className="detail-section"><h3>Largest images</h3><div className="mini-table">{data.topImages.map((image) => <div key={image.name} className="mini-row static"><span className="dot" /><b className="mono-cell" title={image.name}>{image.name.split("/").pop()}</b><span>{bytes(image.bytes)}</span><span /><span /></div>)}</div></section>}
          </>
            : tab === "pods" ? <div className="mini-table node-pods">
              <div className="mini-row static node-pod head"><span /><b>Pod</b><span>CPU used / req / lim</span><span>Memory used / req / lim</span><span>Age</span></div>
              {data.podList.map((pod) => <button key={`${pod.namespace}/${pod.name}`} className="mini-row node-pod" onClick={() => openObject({ kind: "Pod", namespace: pod.namespace, name: pod.name })}>
                <span className={`dot ${pod.phase === "Running" ? "ok" : "bad"}`} /><b title={`${pod.namespace}/${pod.name}`}>{pod.name}<small>{pod.namespace}{pod.daemonSet ? " · daemonset" : ""}{pod.restarts ? ` · ${pod.restarts}↻` : ""}</small></b>
                <span>{pod.cpuUsed === null ? "—" : `${pod.cpuUsed}m`} / {pod.cpuRequest || "—"}{pod.cpuRequest ? "m" : ""} / {pod.cpuLimit ? `${pod.cpuLimit}m` : "∞"}</span>
                <span>{bytes(pod.memUsed)} / {pod.memRequest ? bytes(pod.memRequest) : "—"} / {pod.memLimit ? bytes(pod.memLimit) : "∞"}</span>
                <span>{ago(pod.createdAt)}</span></button>)}
            </div>
              : tab === "events" ? (data.events.length ? <div className="event-list">{data.events.map((event, index) => <div className="event" key={`${event.time}-${index}`}><span className="event-time">{ago(event.time)}</span><i className={`event-dot ${event.type === "Warning" ? "warn" : ""}`} /><div className="event-text"><strong>{event.reason}</strong><span>{event.message}{event.count > 1 ? ` (×${event.count})` : ""}</span></div></div>)}</div> : <div className="tile-state small"><p>No recent events for this node.</p></div>)
                : tab === "labels" ? <section className="detail-section">
                  <h3>Taints</h3><div className="label-chips">{data.taints.length ? data.taints.map((taint) => <code key={taint}>{taint}</code>) : <span className="field-note">None</span>}</div>
                  <h3>Labels</h3><div className="label-chips">{Object.entries(data.labels).map(([key, value]) => <code key={key}>{key}={value}</code>)}</div>
                  <h3>Annotations</h3><div className="label-chips">{Object.entries(data.annotations).map(([key, value]) => <code key={key} title={value}>{key}={value.length > 60 ? `${value.slice(0, 60)}…` : value}</code>)}</div>
                </section>
                  : data.history.length ? <div className="mini-table">{data.history.map((row, index) => <div key={index} className="mini-row static history-row"><span className={`dot ${row.ok ? "ok" : "bad"}`} /><b>{row.action}</b><span>{row.user}</span><span>{ago(row.time)} ago</span><span className="condition-message" title={row.result}>{row.result}</span></div>)}</div> : <div className="tile-state small"><p>No actions taken from KubeMan on this node yet.</p></div>}
      </div>
    </aside>
  </div>;
}

function ResourceLine({ label, used, requested, limits, total, format }: { label: string; used: number | null; requested: number; limits: number; total: number; format: (value: number) => string }) {
  return <div className="resource-line">
    <span className="resource-label">{label}</span>
    <Meter used={used} requested={requested} total={total} label={`${label}: used (solid) and requested (outline)`} />
    <span className="resource-figures">{used === null ? "—" : format(used)} used{requested ? ` · ${format(requested)} requested` : ""}{limits ? ` · ${format(limits)} limits${limits > total ? " (overcommitted)" : ""}` : ""} · {format(total)} {label === "Root disk" || label === "Image disk" ? "total" : "allocatable"}</span>
  </div>;
}
