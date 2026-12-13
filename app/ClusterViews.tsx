"use client";

import { useMemo, useState } from "react";

import { api } from "./api";
import { DiffView } from "./AuditAdmin";
import { ago, useClusterData } from "./clusterData";

/** An object the detail panel can open (docker/kubeman_k8s.py RESOURCES). */
export type ObjectRef = { kind: string; namespace: string; name: string };
export const OPENABLE = new Set(["Pod", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob", "Service", "Ingress", "PersistentVolumeClaim"]);

export type Insight = { level: "error" | "warning" | "info"; title: string; detail: string };
export type OverviewInsight = { level: "error" | "warning" | "info"; kind: string; namespace: string; name: string; title: string };
type Container = {
  name: string; image: string; ready: boolean; restarts: number; state: string; reason: string; message: string; startedAt: string;
  lastTermination: { reason: string; exitCode: number | null; finishedAt: string } | null;
  requests: Record<string, string>; limits: Record<string, string>; ports: string[]; probes: string[];
};
type DetailPod = { name: string; status: string; ready: string; restarts: number; node: string; createdAt: string; healthy: boolean; containers: string[]; lastReason: string };
type Revision = { revision: number; replicaSet: string; images: string[]; replicas: number; createdAt: string; current: boolean };
type HistoryRow = { time: string; user: string; action: string; detail: string; ok: boolean; result: string };
type EventRow = { type: string; reason: string; message: string; kind: string; name: string; count: number; time: string };
export type ObjectDetail = {
  kind: string; name: string; namespace: string; createdAt: string; labels: Record<string, string>;
  facts: { label: string; value: string }[]; containers: Container[]; pods: DetailPod[]; revisions: Revision[];
  conditions: { type: string; status: string; reason: string; message: string }[]; actions: string[];
  insights: Insight[]; events: EventRow[]; history: HistoryRow[]; warnings: string[];
  replicas?: { desired: number; ready: number; updated: number; available: number };
  hpa?: { min: number; max: number; current: number; desired: number }; scaleNote?: string;
  owner?: { kind: string; name: string } | null;
};
type LogsView = { text: string; truncated: boolean; fetchedAt: string };

const LEVEL_ICON: Record<Insight["level"], string> = { error: "!", warning: "▲", info: "i" };

/** "Needs attention" list at the top of the Kubernetes tile. */
export function InsightsStrip({ insights, total, open }: { insights: OverviewInsight[]; total: number; open: (ref: ObjectRef) => void }) {
  const [expanded, setExpanded] = useState(false);
  if (!insights.length) return <div className="insights-strip ok"><span className="insight-icon ok">✓</span><span>Nothing needs attention: workloads are ready and nothing is crash-looping.</span></div>;
  const errors = insights.filter((item) => item.level === "error").length;
  const shown = expanded ? insights : insights.slice(0, 3);
  return <div className={`insights-strip ${errors ? "bad" : "warn"}`}>
    <div className="insights-head"><strong>{total} thing{total === 1 ? "" : "s"} need{total === 1 ? "s" : ""} attention</strong>{insights.length > 3 && <button className="link-btn" onClick={() => setExpanded((value) => !value)}>{expanded ? "Show less" : `Show all ${insights.length}`}</button>}</div>
    {shown.map((item) => {
      const openable = OPENABLE.has(item.kind) && Boolean(item.namespace);
      return <button key={`${item.kind}/${item.namespace}/${item.name}/${item.title}`} className={`insight-row ${item.level}`} disabled={!openable} onClick={() => openable && open(item)}>
        <span className={`insight-icon ${item.level}`}>{LEVEL_ICON[item.level]}</span>
        <span className="insight-target">{item.kind.toLowerCase()}/{item.name}{item.namespace ? <small>{item.namespace}</small> : null}</span>
        <span className="insight-title">{item.title}</span>{openable && <span className="insight-go">›</span>}
      </button>;
    })}
  </div>;
}

export type WorkloadSummary = { kind: string; name: string; namespace: string; createdAt: string; desired: number; ready: number; healthy: boolean };

export function WorkloadsTable({ workloads, allNamespaces, open }: { workloads: WorkloadSummary[]; allNamespaces: boolean; open: (ref: ObjectRef) => void }) {
  if (!workloads.length) return <div className="tile-state small"><p>No deployments, stateful sets or daemon sets here.</p></div>;
  return <div className="resource-table clickable">
    <div className="table-row table-head"><span>Workload</span><span>Kind</span><span>Ready</span><span>Age</span></div>
    {workloads.map((item) => {
      const share = item.desired ? Math.min(100, Math.round((item.ready / item.desired) * 100)) : 100;
      return <button className="table-row" key={`${item.kind}/${item.namespace}/${item.name}`} onClick={() => open(item)}>
        <div className="resource-name"><span className="kind">{KIND_SHORT[item.kind] ?? item.kind.slice(0, 2)}</span><span className="resource-label"><b>{item.name}</b>{allNamespaces && <small>{item.namespace}</small>}</span></div>
        <span>{item.kind}</span>
        <span className={`ready-cell ${item.healthy ? "" : item.ready ? "warn" : "bad"}`}><i style={{ width: `${share}%` }} />{item.ready}/{item.desired}</span>
        <span>{ago(item.createdAt)}</span>
      </button>;
    })}
  </div>;
}

export const KIND_SHORT: Record<string, string> = { Pod: "P", Deployment: "D", StatefulSet: "ST", DaemonSet: "DS", Service: "SVC", Ingress: "IN", Job: "J", CronJob: "CJ", ReplicaSet: "RS", PersistentVolumeClaim: "PVC" };

type DetailTab = "overview" | "logs" | "events" | "yaml" | "history";

/** Side panel for one object: insights, facts, containers, pods, logs, events,
 * YAML, history, and the actions the user may take. */
export function DetailPanel({ context, target, canManage, canTerminal, close, open, runInTerminal, notify }: {
  context: string; target: ObjectRef; canManage: boolean; canTerminal: boolean; close: () => void; open: (ref: ObjectRef) => void;
  runInTerminal: (command: string, run: boolean) => void; notify: (message: string) => void;
}) {
  const [tab, setTab] = useState<DetailTab>("overview");
  const [revision, setRevision] = useState(0);
  const query = `context=${encodeURIComponent(context)}&namespace=${encodeURIComponent(target.namespace)}&kind=${encodeURIComponent(target.kind)}&name=${encodeURIComponent(target.name)}`;
  const view = useClusterData<ObjectDetail>(`/_km/k8s/detail?${query}`, 10000, revision);
  const data = view.data;
  const [busy, setBusy] = useState("");
  const [scaleTo, setScaleTo] = useState("");

  async function act(action: string, extra: Record<string, unknown> = {}, confirmText = "") {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(action);
    try {
      const result = await api<{ message: string }>("/_km/k8s/action", { method: "POST", body: { context, namespace: target.namespace, kind: target.kind, name: target.name, action, ...extra } });
      notify(result.message || `${action} done`);
      setRevision((value) => value + 1);
      if (action === "delete") close();
    } catch (failure) { notify(failure instanceof Error ? failure.message : `${action} failed`); }
    finally { setBusy(""); }
  }

  const failingPod = data?.pods.find((pod) => !pod.healthy) ?? data?.pods[0];
  const execPod = target.kind === "Pod" ? target.name : failingPod?.name;
  const title = `${target.kind} ${target.name}`;
  const errorCount = data?.insights.filter((item) => item.level === "error").length ?? 0;
  const actions = data?.actions ?? [];
  const scalable = actions.includes("scale");
  const previous = data?.revisions.find((item) => !item.current);

  return <div className="detail-backdrop" onMouseDown={(event) => event.target === event.currentTarget && close()}>
    <aside className="detail-panel" role="dialog" aria-modal="true" aria-label={title}>
      <header className="detail-head">
        <div className="detail-title"><span className="kind">{KIND_SHORT[target.kind] ?? "?"}</span><div><h2>{target.name}</h2><span>{target.kind} · {target.namespace}{data ? ` · created ${ago(data.createdAt)} ago` : ""}{data?.owner ? <> · owned by <button className="link-btn" onClick={() => open({ kind: data.owner!.kind, namespace: target.namespace, name: data.owner!.name })}>{data.owner.kind.toLowerCase()}/{data.owner.name}</button></> : null}</span></div></div>
        <div className="detail-head-tools"><button className={`tiny-btn ${view.refreshing ? "spinning" : ""}`} title="Refresh" aria-label="Refresh" onClick={() => setRevision((value) => value + 1)}>↻</button><button className="tiny-btn" onClick={close} aria-label="Close">×</button></div>
      </header>
      {data && (actions.length > 0) && <div className="detail-actions">
        {actions.includes("logs") && <button className="secondary" onClick={() => setTab("logs")}>Logs</button>}
        {canTerminal && execPod && (actions.includes("exec") || actions.includes("logs")) && <button className="secondary" title={`kubectl exec into ${execPod}`} onClick={() => runInTerminal(`kubectl exec -it -n ${target.namespace} ${execPod} -- sh -c 'command -v bash >/dev/null && exec bash || exec sh'`, true)}>Shell ›_</button>}
        {canManage && actions.includes("restart") && <button className="secondary" disabled={Boolean(busy)} onClick={() => act("restart", {}, `Restart ${title}? Pods are replaced one by one (rolling restart).`)}>{busy === "restart" ? "Restarting…" : "Restart"}</button>}
        {canManage && scalable && <span className="scale-control"><input type="number" min={0} max={100} placeholder={String(data.replicas?.desired ?? "")} value={scaleTo} onChange={(event) => setScaleTo(event.target.value)} aria-label="Replicas" /><button className="secondary" disabled={Boolean(busy) || scaleTo === ""} onClick={() => act("scale", { replicas: Number(scaleTo) }, Number(scaleTo) === 0 ? `Scale ${title} to 0? It stops serving.` : "").then(() => setScaleTo(""))}>{busy === "scale" ? "Scaling…" : "Scale"}</button></span>}
        {canManage && actions.includes("rollback") && previous && <button className="secondary" disabled={Boolean(busy)} onClick={() => act("rollback", { revision: previous.revision }, `Roll ${title} back to revision ${previous.revision} (${previous.images.join(", ")})?`)}>{busy === "rollback" ? "Rolling back…" : `Roll back to r${previous.revision}`}</button>}
        {canManage && actions.includes("run") && <button className="secondary" disabled={Boolean(busy)} onClick={() => act("run", {}, `Start a run of ${title} now?`)}>{busy === "run" ? "Starting…" : "Run now"}</button>}
        {canManage && actions.includes("delete") && <button className="secondary danger" disabled={Boolean(busy)} onClick={() => act("delete", {}, `Delete pod ${target.name}? Its controller (if any) creates a replacement.`)}>{busy === "delete" ? "Deleting…" : "Delete pod"}</button>}
        {!canManage && actions.some((action) => ["restart", "scale", "rollback", "run", "delete"].includes(action)) && <span className="tile-hint">Your role can view only.</span>}
      </div>}
      {data?.scaleNote && <div className="tile-banner">{data.scaleNote}</div>}
      <nav className="detail-tabs">{([["overview", `Overview${errorCount ? ` · ${errorCount}` : ""}`], ...(actions.includes("logs") ? [["logs", "Logs"]] : []), ["events", `Events${data ? ` ${data.events.length}` : ""}`], ["yaml", "YAML"], ["history", "History"]] as [DetailTab, string][]).map(([id, label]) => <button key={id} className={tab === id ? "active" : ""} onClick={() => setTab(id)}>{label}</button>)}</nav>
      <div className="detail-body">
        {!data ? (view.error ? <div className="tile-state error"><span className="tile-state-icon">!</span><strong>Couldn’t load {target.kind.toLowerCase()}</strong><p>{view.error}</p></div> : <div className="tile-state"><i className="tile-spinner" /><p>Loading…</p></div>)
          : tab === "overview" ? <DetailOverview data={data} open={open} canManage={canManage} busy={busy} rollback={(item) => act("rollback", { revision: item.revision }, `Roll ${title} back to revision ${item.revision} (${item.images.join(", ")})?`)} showLogs={() => setTab("logs")} />
            : tab === "logs" ? <LogsPane context={context} namespace={target.namespace} pods={target.kind === "Pod" ? [{ name: target.name, containers: data.containers.map((c) => c.name), healthy: true, restarts: data.containers.reduce((sum, c) => sum + c.restarts, 0) }] : data.pods} canTerminal={canTerminal} runInTerminal={runInTerminal} />
              : tab === "events" ? <EventsList events={data.events} />
                : tab === "yaml" ? <YamlEditor context={context} target={target} canManage={canManage} notify={(message) => { notify(message); setRevision((value) => value + 1); }} />
                  : <HistoryList rows={data.history} />}
      </div>
    </aside>
  </div>;
}

function DetailOverview({ data, open, canManage, busy, rollback, showLogs }: { data: ObjectDetail; open: (ref: ObjectRef) => void; canManage: boolean; busy: string; rollback: (item: Revision) => void; showLogs: () => void }) {
  return <>
    <section className="detail-section">
      {data.insights.length ? <ul className="insight-list">{data.insights.map((item) => <li key={item.title} className={item.level}><span className={`insight-icon ${item.level}`}>{LEVEL_ICON[item.level]}</span><div><strong>{item.title}</strong>{item.detail && <p>{item.detail}</p>}</div></li>)}</ul>
        : <div className="insights-strip ok"><span className="insight-icon ok">✓</span><span>No problems found.</span></div>}
      {data.insights.some((item) => /crash|restarted|killed/i.test(item.title)) && data.actions.includes("logs") && <button className="link-btn" onClick={showLogs}>Open logs (previous run) ›</button>}
    </section>
    {data.facts.length > 0 && <section className="detail-section"><dl className="fact-grid">{data.facts.map((fact) => <div key={fact.label}><dt>{fact.label}</dt><dd title={fact.value}>{fact.value}</dd></div>)}</dl></section>}
    {data.containers.length > 0 && <section className="detail-section"><h3>Containers</h3>{data.containers.map((container) => <div className={`container-card ${container.ready ? "" : "bad"}`} key={container.name}>
      <div className="container-head"><strong>{container.name}</strong><span className={container.ready ? "status-ok" : "status-bad"}>{container.reason || container.state}{container.restarts ? ` · ${container.restarts}↻` : ""}</span></div>
      <code className="container-image">{container.image}</code>
      {container.message && <p className="container-message">{container.message}</p>}
      <div className="container-meta">
        <span>CPU {container.requests.cpu ?? "—"} / {container.limits.cpu ?? "∞"}</span><span>Mem {container.requests.memory ?? "—"} / {container.limits.memory ?? "∞"}</span>
        {container.ports.length > 0 && <span>Ports {container.ports.join(", ")}</span>}<span>Probes {container.probes.join(", ") || "none"}</span>
        {container.lastTermination && <span className="status-warn">Last exit {container.lastTermination.reason} ({container.lastTermination.exitCode}) {container.lastTermination.finishedAt ? `${ago(container.lastTermination.finishedAt)} ago` : ""}</span>}
      </div>
    </div>)}</section>}
    {data.pods.length > 0 && data.kind !== "Pod" && <section className="detail-section"><h3>Pods · {data.pods.filter((pod) => pod.healthy).length}/{data.pods.length} healthy</h3><div className="mini-table">{data.pods.map((pod) => <button key={pod.name} className="mini-row" onClick={() => open({ kind: "Pod", namespace: data.namespace, name: pod.name })}>
      <span className={`dot ${pod.healthy ? "ok" : "bad"}`} /><b>{pod.name}</b><span className={pod.healthy ? "" : "status-bad"}>{pod.status}{pod.lastReason && pod.lastReason !== pod.status ? ` (last: ${pod.lastReason})` : ""}</span><span>{pod.ready}{pod.restarts ? ` · ${pod.restarts}↻` : ""}</span><span>{ago(pod.createdAt)}</span></button>)}</div></section>}
    {data.revisions.length > 0 && <section className="detail-section"><h3>Revisions</h3><div className="mini-table">{data.revisions.map((item) => <div key={item.replicaSet} className="mini-row static">
      <span className={`dot ${item.current ? "ok" : ""}`} /><b>r{item.revision}{item.current ? " · current" : ""}</b><span className="mono-cell" title={item.images.join(", ")}>{item.images.map((image) => image.split("/").pop()).join(", ")}</span><span>{ago(item.createdAt)}</span>
      {canManage && !item.current ? <button className="secondary" disabled={Boolean(busy)} onClick={() => rollback(item)}>Roll back</button> : <span />}
    </div>)}</div></section>}
    {data.conditions.length > 0 && <section className="detail-section"><h3>Conditions</h3><div className="mini-table">{data.conditions.map((item) => <div key={item.type} className="mini-row static" title={item.message}><span className={`dot ${item.status === "True" ? "ok" : "bad"}`} /><b>{item.type}</b><span>{item.reason || item.status}</span><span className="condition-message">{item.message}</span></div>)}</div></section>}
    {Object.keys(data.labels).length > 0 && <section className="detail-section"><h3>Labels</h3><div className="label-chips">{Object.entries(data.labels).map(([key, value]) => <code key={key}>{key}={value}</code>)}</div></section>}
    {data.warnings.length > 0 && <div className="tile-banner">Some related objects are hidden by Kubernetes permissions: {data.warnings[0]}</div>}
  </>;
}

type LogPod = { name: string; containers: string[]; healthy: boolean; restarts: number };

function LogsPane({ context, namespace, pods, canTerminal, runInTerminal }: { context: string; namespace: string; pods: LogPod[]; canTerminal: boolean; runInTerminal: (command: string, run: boolean) => void }) {
  const firstBad = pods.find((pod) => !pod.healthy) ?? pods[0];
  const [podName, setPodName] = useState(firstBad?.name ?? "");
  const pod = pods.find((item) => item.name === podName) ?? firstBad;
  const [container, setContainer] = useState("");
  const chosenContainer = pod && pod.containers.includes(container) ? container : pod?.containers[0] ?? "";
  const [previous, setPrevious] = useState(false);
  const [tail, setTail] = useState(300);
  const [follow, setFollow] = useState(true);
  const [filter, setFilter] = useState("");
  const [wrap, setWrap] = useState(false);
  const [revision, setRevision] = useState(0);
  const url = pod ? `/_km/k8s/logs?context=${encodeURIComponent(context)}&namespace=${encodeURIComponent(namespace)}&pod=${encodeURIComponent(pod.name)}&container=${encodeURIComponent(chosenContainer)}&previous=${previous ? 1 : 0}&tail=${tail}` : "";
  const logs = useClusterData<LogsView>(url, follow && !previous ? 5000 : 0, revision);
  const lines = useMemo(() => {
    const all = (logs.data?.text ?? "").split("\n").filter(Boolean);
    if (!filter) return all;
    const needle = filter.toLowerCase();
    return all.filter((line) => line.toLowerCase().includes(needle));
  }, [logs.data, filter]);
  if (!pod) return <div className="tile-state small"><p>No pods to read logs from.</p></div>;
  function download() {
    const blob = new Blob([logs.data?.text ?? ""], { type: "text/plain" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `${pod!.name}-${chosenContainer}${previous ? "-previous" : ""}.log`;
    link.click();
    URL.revokeObjectURL(link.href);
  }
  return <div className="logs-pane">
    <div className="logs-tools">
      {pods.length > 1 && <select value={pod.name} onChange={(event) => setPodName(event.target.value)} aria-label="Pod">{pods.map((item) => <option key={item.name} value={item.name}>{item.healthy ? "" : "⚠ "}{item.name}</option>)}</select>}
      {pod.containers.length > 1 && <select value={chosenContainer} onChange={(event) => setContainer(event.target.value)} aria-label="Container">{pod.containers.map((name) => <option key={name}>{name}</option>)}</select>}
      <select value={tail} onChange={(event) => setTail(Number(event.target.value))} aria-label="Lines">{[100, 300, 1000, 5000].map((count) => <option key={count} value={count}>last {count}</option>)}</select>
      <label className="check"><input type="checkbox" checked={previous} onChange={(event) => setPrevious(event.target.checked)} />Previous run</label>
      <label className="check"><input type="checkbox" checked={follow} disabled={previous} onChange={(event) => setFollow(event.target.checked)} />Live</label>
      <label className="check"><input type="checkbox" checked={wrap} onChange={(event) => setWrap(event.target.checked)} />Wrap</label>
      <input className="logs-filter" placeholder="Filter lines…" value={filter} onChange={(event) => setFilter(event.target.value)} />
      <span className="logs-buttons"><button className="tiny-btn" title="Reload" aria-label="Reload logs" onClick={() => setRevision((value) => value + 1)}>↻</button><button className="tiny-btn" title="Download" aria-label="Download logs" disabled={!logs.data} onClick={download}>⇩</button>{canTerminal && <button className="tiny-btn" title="Follow in the terminal" aria-label="Follow in the terminal" onClick={() => runInTerminal(`kubectl logs -f --tail=100 -n ${namespace} ${pod.name} -c ${chosenContainer}`, true)}>›_</button>}</span>
    </div>
    {logs.error && !logs.data ? <div className="tile-state small"><p>{logs.error}</p>{!previous && pod.restarts > 0 && <button className="secondary" onClick={() => setPrevious(true)}>Show the previous run</button>}</div>
      : !logs.data ? <div className="tile-state small"><i className="tile-spinner" /></div>
        : <pre className={`logs-text ${wrap ? "wrap" : ""}`}>{lines.length ? lines.map((line, index) => { const space = line.indexOf(" "); const stamp = /^\d{4}-\d\d-\d\dT/.test(line) ? line.slice(0, space) : ""; const text = stamp ? line.slice(space + 1) : line; return <div key={index} className={/\b(error|exception|fatal|panic)\b/i.test(text) ? "log-error" : /\bwarn(ing)?\b/i.test(text) ? "log-warn" : ""}>{stamp && <span className="log-time" title={stamp}>{stamp.slice(11, 19)}</span>}{text}</div>; }) : <div className="log-empty">{filter ? "No lines match the filter." : "No log lines."}</div>}</pre>}
    {logs.data && <div className="logs-foot">{lines.length} line{lines.length === 1 ? "" : "s"}{filter ? " match" : ""}{logs.data.truncated ? " · truncated to the last 1 MB" : ""} · {follow && !previous ? "live, every 5s" : `fetched ${ago(logs.data.fetchedAt)} ago`}</div>}
  </div>;
}

function EventsList({ events }: { events: EventRow[] }) {
  if (!events.length) return <div className="tile-state small"><p>No events for this object right now (Kubernetes keeps them about an hour).</p></div>;
  return <div className="event-list">{events.map((event, index) => <div className="event" key={`${event.time}-${index}`}><span className="event-time" title={event.time ? new Date(event.time).toLocaleString() : ""}>{ago(event.time)}</span><i className={`event-dot ${event.type === "Warning" ? "warn" : ""}`} /><div className="event-text"><strong>{event.reason} · {event.kind.toLowerCase()}/{event.name}</strong><span>{event.message}{event.count > 1 ? ` (×${event.count})` : ""}</span></div></div>)}</div>;
}

type Editable = { yaml: string; resourceVersion: string; versions: VersionRow[] };
type VersionRow = { id: string; at: string; user: string; action: string; added: number; removed: number };
type VersionView = VersionRow & { before: string; after: string; diff: string };

/** View the object's YAML; with write access, edit it: review a server-side
 * dry-run diff, then apply. Every apply keeps the previous version. */
function YamlEditor({ context, target, canManage, notify }: { context: string; target: ObjectRef; canManage: boolean; notify: (message: string) => void }) {
  const [revision, setRevision] = useState(0);
  const base = `context=${encodeURIComponent(context)}&namespace=${encodeURIComponent(target.namespace)}&kind=${encodeURIComponent(target.kind)}&name=${encodeURIComponent(target.name)}`;
  const view = useClusterData<Editable>(`/_km/k8s/editable?${base}`, 0, revision);
  const [draft, setDraft] = useState<string | null>(null);
  const [review, setReview] = useState<{ text: string; diff: string; added: number; removed: number } | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [openVersion, setOpenVersion] = useState("");
  const body = { context, namespace: target.namespace, kind: target.kind, name: target.name };

  async function send<T>(path: string, extra: Record<string, unknown>, name: string) {
    setBusy(name); setError("");
    try { return await api<T>(path, { method: "POST", body: { ...body, ...extra } }); }
    catch (failure) { setError(failure instanceof Error ? failure.message : `${name} failed`); return null; }
    finally { setBusy(""); }
  }
  async function doReview() {
    if (draft === null) return;
    const result = await send<{ diff: string; added: number; removed: number }>("/_km/k8s/review", { yaml: draft }, "review");
    if (result) setReview({ text: draft, ...result });
  }
  async function doApply() {
    if (!review || draft !== review.text) return;
    if (!window.confirm(`Apply ${review.added} added / ${review.removed} removed line(s) to ${target.kind} ${target.name}?`)) return;
    const result = await send<{ message: string }>("/_km/k8s/apply", { yaml: draft }, "apply");
    if (result) { notify(result.message); setDraft(null); setReview(null); setRevision((value) => value + 1); }
  }
  async function doRestore(id: string) {
    if (!window.confirm(`Put ${target.kind} ${target.name} back to how it was before this change? This is applied now, as a new version.`)) return;
    const result = await send<{ message: string }>("/_km/k8s/restore", { version: id, side: "before" }, "restore");
    if (result) { notify(result.message); setOpenVersion(""); setRevision((value) => value + 1); }
  }

  if (!view.data) return view.error ? <div className="tile-state small"><p>{view.error}</p></div> : <div className="tile-state small"><i className="tile-spinner" /></div>;
  const editing = draft !== null;
  const reviewed = review && review.text === draft;
  return <div className="yaml-editor">
    <div className="yaml-bar">
      {!editing ? <>
        {canManage && <button className="primary" onClick={() => { setDraft(view.data!.yaml); setReview(null); setError(""); }}>Edit</button>}
        <button className="secondary" onClick={() => navigator.clipboard?.writeText(view.data!.yaml).catch(() => undefined)}>Copy</button>
        <span className="field-note">Status and server-managed fields are hidden.{canManage ? "" : " Your role can view only."}</span>
      </> : <>
        <button className="secondary" disabled={Boolean(busy)} onClick={doReview}>{busy === "review" ? "Checking with the cluster…" : "Review changes"}</button>
        <button className="primary" disabled={Boolean(busy) || !reviewed || !review?.added && !review?.removed} onClick={doApply} title={reviewed ? "" : "Review the changes first"}>{busy === "apply" ? "Applying…" : "Apply"}</button>
        <button className="secondary" disabled={Boolean(busy)} onClick={() => { setDraft(null); setReview(null); setError(""); }}>Cancel</button>
        <span className="spacer" /><span className="field-note">Kind, name and namespace must stay; resourceVersion {view.data.resourceVersion} guards against overwriting someone else’s change.</span>
      </>}
    </div>
    {editing ? <textarea className="yaml-text" value={draft} spellCheck={false} autoCapitalize="off" autoCorrect="off" aria-label="YAML"
      onChange={(event) => setDraft(event.target.value)}
      onKeyDown={(event) => {
        if (event.key !== "Tab") return;
        event.preventDefault();
        const area = event.currentTarget; const start = area.selectionStart; const end = area.selectionEnd;
        const next = `${area.value.slice(0, start)}  ${area.value.slice(end)}`;
        setDraft(next);
        requestAnimationFrame(() => { area.selectionStart = area.selectionEnd = start + 2; });
      }} /> : <pre className="logs-text">{view.data.yaml}</pre>}
    {(error || (editing && review)) && <div className="yaml-review">
      {error && <div className="modal-error">{error}</div>}
      {editing && review && (reviewed ? (review.added || review.removed ? <><strong>{review.added} line{review.added === 1 ? "" : "s"} added, {review.removed} removed — accepted by the cluster (dry run)</strong><DiffView diff={review.diff} /></> : <span>No changes compared to what is live.</span>) : <span className="field-note">You changed the YAML since the review — review again before applying.</span>)}
    </div>}
    {!editing && view.data.versions.length > 0 && <div className="version-list"><section className="detail-section"><h3>Versions edited in KubeMan</h3><div className="mini-table">
      {view.data.versions.map((item) => <div key={item.id}>
        <button className="mini-row" onClick={() => setOpenVersion((current) => current === item.id ? "" : item.id)}><span className={`dot ${item.action === "restore" ? "" : "ok"}`} /><b>{item.action === "restore" ? "Restored" : "Edited"} by {item.user}</b><span>+{item.added} −{item.removed}</span><span>{ago(item.at)} ago</span><span>{openVersion === item.id ? "▾" : "▸"}</span></button>
        {openVersion === item.id && <VersionDetail query={`${base}&id=${encodeURIComponent(item.id)}`} canManage={canManage} busy={busy === "restore"} restore={() => doRestore(item.id)} />}
      </div>)}
    </div></section></div>}
  </div>;
}

function VersionDetail({ query, canManage, busy, restore }: { query: string; canManage: boolean; busy: boolean; restore: () => void }) {
  const view = useClusterData<VersionView>(`/_km/k8s/version?${query}`, 0, 0);
  if (!view.data) return <div className="tile-state small">{view.error ? <p>{view.error}</p> : <i className="tile-spinner" />}</div>;
  return <div className="audit-detail"><DiffView diff={view.data.diff || "(no textual change)"} />{canManage && <button className="secondary" disabled={busy} onClick={restore}>{busy ? "Restoring…" : "Restore the state before this change"}</button>}</div>;
}

function HistoryList({ rows }: { rows: HistoryRow[] }) {
  if (!rows.length) return <div className="tile-state small"><p>No actions taken from KubeMan on this object yet.</p></div>;
  return <div className="mini-table">{rows.map((row, index) => <div key={`${row.time}-${index}`} className="mini-row static history-row"><span className={`dot ${row.ok ? "ok" : "bad"}`} /><b>{row.action}{row.detail ? ` (${row.detail})` : ""}</b><span>{row.user}</span><span title={new Date(row.time).toLocaleString()}>{ago(row.time)} ago</span><span className="condition-message" title={row.result}>{row.result}</span></div>)}</div>;
}

// ------------------------------------------------------------------ flow ---

export type FlowNode = {
  id: string; kind: string; type: string; name: string; namespace: string; role: string; column: number;
  healthy: boolean; detail: string; issues: string[]; badges: string[]; iamRole?: string; check?: DepCheck;
};
type DepCheck = { state: "found" | "missing" | "outside" | "denied" | "error" | "unchecked"; status?: string; summary: string; facts: [string, string][]; sameVpc?: boolean | null; issues: [string, string][]; consoleUrl?: string };
type DepChecks = { accountId: string; region: string; vpcId: string; results: Record<string, DepCheck>; checkedAt: string };
type FlowEdge = { from: string; to: string; kind: "traffic" | "calls" | "uses" | "storage"; label: string };
type FlowData = {
  direction: "all" | "inbound" | "outbound"; columns: string[]; nodes: FlowNode[]; edges: FlowEdge[];
  namespaces: string[]; hiddenSystem: boolean; truncated: boolean; issues: number; dependencies: string[]; warnings: string[]; fetchedAt: string;
};

const BOX = { width: 184, height: 52, columnGap: 72, rowGap: 12, pad: 16, nsGap: 20 };
const TYPE_TONE: Record<string, string> = {
  Ingress: "entry", LoadBalancer: "entry", Service: "service", PVC: "storage", External: "external",
  Deployment: "workload", StatefulSet: "workload", DaemonSet: "workload", CronJob: "workload", Job: "workload", Pod: "workload",
};
const TYPE_TAG: Record<string, string> = {
  Ingress: "ING", LoadBalancer: "LB", Service: "SVC", Deployment: "DEP", StatefulSet: "STS", DaemonSet: "DS", CronJob: "CRON", Job: "JOB", Pod: "POD",
  PVC: "PVC", RDS: "RDS", DocumentDB: "DOCDB", ElastiCache: "CACHE", MemoryDB: "MEMDB", SQS: "SQS", SNS: "SNS", DynamoDB: "DDB", S3: "S3",
  OpenSearch: "OS", MSK: "MSK", "Secrets Manager": "SM", Kinesis: "KIN", EventBridge: "EVB", Lambda: "λ", External: "EXT",
};

function flowOpenable(node: FlowNode): ObjectRef | null {
  if (node.type === "LoadBalancer") return { kind: "Service", namespace: node.namespace, name: node.name };
  if (node.type === "PVC") return node.name.includes("*") ? null : { kind: "PersistentVolumeClaim", namespace: node.namespace, name: node.name };
  return OPENABLE.has(node.kind) && node.namespace ? { kind: node.kind, namespace: node.namespace, name: node.name } : null;
}

/** Entry → service → workload → dependencies, with namespace and direction controls. */
export function FlowView({ context, namespace, namespaces, chooseNamespace, revision, open }: {
  context: string; namespace: string; namespaces: string[]; chooseNamespace: (value: string) => void; revision: number; open: (ref: ObjectRef) => void;
}) {
  const [direction, setDirection] = useState<FlowData["direction"]>(() => {
    try { return (window.localStorage.getItem("kubeman-flow-direction") as FlowData["direction"]) || "all"; } catch { return "all"; }
  });
  const [showSystem, setShowSystem] = useState(false);
  const [search, setSearch] = useState("");
  const [onlyIssues, setOnlyIssues] = useState(false);
  const [selected, setSelected] = useState("");
  const fit = typeof window !== "undefined" && window.matchMedia("(max-width: 760px)").matches ? 0.55 : 0.9;
  const [scale, setScale] = useState(fit);
  const url = `/_km/k8s/flow?context=${encodeURIComponent(context)}&namespace=${encodeURIComponent(namespace)}&direction=${direction}&system=${showSystem ? "show" : "hide"}`;
  const flow = useClusterData<FlowData>(url, 30000, revision);
  const hasAws = Boolean(flow.data?.nodes.some((node) => node.role === "external" && node.type !== "External"));
  // AWS lookups of the dependencies, in the cluster's own account and region (cached 2 minutes server-side).
  const checks = useClusterData<DepChecks>(hasAws && direction !== "inbound" ? `/_km/k8s/dependencies?context=${encodeURIComponent(context)}&namespace=${encodeURIComponent(namespace)}&system=${showSystem ? "show" : "hide"}` : "", 120000, revision);
  const data = useMemo(() => {
    if (!flow.data) return null;
    const results = checks.data?.results ?? {};
    return {
      ...flow.data, nodes: flow.data.nodes.map((node) => {
        const check = results[node.id];
        if (!check) return node;
        const tag = check.state === "found" ? (check.sameVpc === true ? "✓ same VPC" : check.sameVpc === false ? "✓ other VPC" : "✓ found") : check.state === "missing" ? "not found" : check.state === "outside" ? "not checked" : check.state === "denied" ? "no access" : "";
        return {
          ...node, check, detail: check.summary || node.detail, badges: tag ? [tag, ...node.badges] : node.badges,
          issues: [...node.issues, ...check.issues.filter(([level]) => level !== "info").map(([, text]) => text)],
          healthy: node.healthy && check.state !== "missing" && !check.issues.some(([level]) => level === "error"),
        };
      }),
    };
  }, [flow.data, checks.data]);

  function chooseDirection(value: FlowData["direction"]) {
    setDirection(value);
    setSelected("");
    try { window.localStorage.setItem("kubeman-flow-direction", value); } catch { /* Storage unavailable. */ }
  }

  const graph = useMemo(() => {
    if (!data) return null;
    const needle = search.trim().toLowerCase();
    let nodes = data.nodes;
    if (onlyIssues) {
      const bad = new Set(nodes.filter((node) => node.issues.length || !node.healthy).map((node) => node.id));
      const near = new Set(bad);
      data.edges.forEach((edge) => { if (bad.has(edge.from)) near.add(edge.to); if (bad.has(edge.to)) near.add(edge.from); });
      nodes = nodes.filter((node) => near.has(node.id));
    }
    const ids = new Set(nodes.map((node) => node.id));
    const edges = data.edges.filter((edge) => ids.has(edge.from) && ids.has(edge.to));
    const position = new Map<string, { x: number; y: number }>();
    const labels: { x: number; y: number; text: string }[] = [];
    let height = 0;
    // Order each column by where its neighbours in earlier columns sit (fewer crossings),
    // keeping namespaces together when several are shown.
    const placedY = new Map<string, number>();
    const nsOrder = new Map(data.namespaces.map((name, index) => [name, index]));
    data.columns.forEach((_, column) => {
      let y = BOX.pad + 26;
      let lastNs: string | null = null;
      const inColumn = nodes.filter((node) => node.column === column);
      const score = new Map(inColumn.map((node) => {
        const ys = edges.filter((edge) => edge.from === node.id || edge.to === node.id)
          .map((edge) => placedY.get(edge.from === node.id ? edge.to : edge.from)).filter((value): value is number => value !== undefined);
        return [node.id, ys.length ? ys.reduce((sum, value) => sum + value, 0) / ys.length : Number.MAX_SAFE_INTEGER];
      }));
      inColumn.sort((a, b) => (namespace ? 0 : (nsOrder.get(a.namespace) ?? 999) - (nsOrder.get(b.namespace) ?? 999)) || score.get(a.id)! - score.get(b.id)! || a.name.localeCompare(b.name));
      inColumn.forEach((node) => {
        const x = BOX.pad + column * (BOX.width + BOX.columnGap);
        if (!namespace && node.namespace !== lastNs && node.namespace) {
          if (lastNs !== null) y += BOX.nsGap - BOX.rowGap;
          labels.push({ x, y: y + 9, text: node.namespace });
          y += 14;
        }
        lastNs = node.namespace;
        position.set(node.id, { x, y });
        placedY.set(node.id, y);
        y += BOX.height + BOX.rowGap;
      });
      height = Math.max(height, y);
    });
    const matches = needle ? new Set(nodes.filter((node) => `${node.name} ${node.type} ${node.namespace} ${node.detail}`.toLowerCase().includes(needle)).map((node) => node.id)) : null;
    return { nodes, edges, position, labels, matches, width: BOX.pad * 2 + data.columns.length * BOX.width + (data.columns.length - 1) * BOX.columnGap, height: height + BOX.pad };
  }, [data, search, onlyIssues, namespace]);

  // Everything upstream and downstream of the selected box.
  const related = useMemo(() => {
    if (!selected || !graph) return null;
    const seen = new Set([selected]);
    for (const forward of [true, false]) {
      const queue = [selected];
      while (queue.length) {
        const current = queue.shift()!;
        graph.edges.forEach((edge) => {
          const [from, to] = forward ? [edge.from, edge.to] : [edge.to, edge.from];
          if (from === current && !seen.has(to)) { seen.add(to); queue.push(to); }
        });
      }
    }
    return seen;
  }, [selected, graph]);

  const chosen = data?.nodes.find((node) => node.id === selected);
  const chosenRef = chosen ? flowOpenable(chosen) : null;
  const typeCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    data?.nodes.filter((node) => node.role === "external" || node.role === "storage").forEach((node) => { counts[node.type] = (counts[node.type] ?? 0) + 1; });
    return Object.entries(counts).sort((a, b) => b[1] - a[1]);
  }, [data]);

  return <div className="flow-live">
    <div className="flow-toolbar">
      <div className="segmented">{(["all", "inbound", "outbound"] as const).map((value) => <button key={value} className={direction === value ? "active" : ""} onClick={() => chooseDirection(value)} title={value === "inbound" ? "How traffic gets in: ingress / load balancer → service → workload" : value === "outbound" ? "What workloads depend on: in-cluster calls, AWS services, external APIs, storage" : "Both"}>{value === "all" ? "All" : value === "inbound" ? "Inbound" : "Outbound"}</button>)}</div>
      <input className="flow-search" placeholder="Find…" value={search} onChange={(event) => setSearch(event.target.value)} aria-label="Find in graph" />
      <label className="check"><input type="checkbox" checked={onlyIssues} onChange={(event) => setOnlyIssues(event.target.checked)} />Problems{data?.issues ? ` (${data.issues})` : ""}</label>
      {!namespace && <label className="check" title="kube-system, kube-public, kube-node-lease, amazon-*"><input type="checkbox" checked={showSystem} onChange={(event) => setShowSystem(event.target.checked)} />System namespaces</label>}
    </div>
    {namespaces.length > 1 && <div className="ns-chips" aria-label="Namespace">
      <button className={!namespace ? "active" : ""} onClick={() => chooseNamespace("")}>All</button>
      {namespaces.filter((name) => showSystem || namespace === name || !/^(kube-|amazon-)/.test(name)).map((name) => <button key={name} className={namespace === name ? "active" : ""} onClick={() => chooseNamespace(namespace === name ? "" : name)}>{name}</button>)}
    </div>}
    {!data ? (flow.error ? <div className="tile-state error"><span className="tile-state-icon">!</span><strong>Couldn’t build the flow</strong><p>{flow.error}</p></div> : <div className="tile-state"><i className="tile-spinner" /><p>Reading services, workloads and their configuration…</p></div>)
      : !graph || !graph.nodes.length ? <div className="tile-state"><span className="tile-state-icon">⌘</span><strong>Nothing to draw</strong><p>{direction === "outbound" ? "No dependencies found in environment variables, ConfigMaps or volumes here." : onlyIssues ? "No problems in this view." : "No services, ingresses or workloads in this scope."}</p></div>
        : <div className="flow-canvas">
          <svg className="flow-svg" width={graph.width * scale} height={graph.height * scale} viewBox={`0 0 ${graph.width} ${graph.height}`} role="img" aria-label="Resource flow graph">
            <defs>{(["traffic", "calls", "uses", "storage"] as const).map((kind) => <marker key={kind} id={`arrow-${kind}`} viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" className={`flow-arrow ${kind}`} /></marker>)}</defs>
            {data.columns.map((label, column) => <text key={label} className="flow-col" x={BOX.pad + column * (BOX.width + BOX.columnGap)} y={BOX.pad + 8}>{label.toUpperCase()} · {graph.nodes.filter((node) => node.column === column).length}</text>)}
            {graph.labels.map((label) => <text key={`${label.x}-${label.y}`} className="flow-ns" x={label.x} y={label.y}>{label.text}</text>)}
            {graph.edges.map((edge) => {
              const from = graph.position.get(edge.from); const to = graph.position.get(edge.to);
              if (!from || !to) return null;
              const back = to.x <= from.x;
              const y1 = from.y + BOX.height / 2, y2 = to.y + BOX.height / 2;
              const x1 = back ? from.x : from.x + BOX.width, x2 = back ? to.x + BOX.width : to.x;
              const bend = back ? -Math.max(40, Math.abs(x1 - x2) * 0.35) : (x2 - x1) / 2;
              const d = back ? `M${x1},${y1} C${x1 + bend},${y1 - 26} ${x2 - bend},${y2 + 26} ${x2},${y2}` : `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`;
              const on = related ? related.has(edge.from) && related.has(edge.to) : graph.matches ? graph.matches.has(edge.from) || graph.matches.has(edge.to) : true;
              return <path key={`${edge.from}>${edge.to}`} className={`flow-link ${edge.kind} ${related || graph.matches ? (on ? "on" : "dim") : ""}`} d={d} markerEnd={`url(#arrow-${edge.kind})`}><title>{`${edge.kind}${edge.label ? `: ${edge.label}` : ""}`}</title></path>;
            })}
            {graph.nodes.map((node) => {
              const at = graph.position.get(node.id);
              if (!at) return null;
              const tone = TYPE_TONE[node.type] ?? "aws";
              const dim = related ? !related.has(node.id) : graph.matches ? !graph.matches.has(node.id) : false;
              const tag = TYPE_TAG[node.type] ?? node.type.slice(0, 4).toUpperCase();
              return <g key={node.id} className={`flow-box tone-${tone} ${node.healthy && !node.issues.length ? "" : node.healthy ? "warn" : "bad"} ${selected === node.id ? "on" : dim ? "dim" : ""}`} transform={`translate(${at.x},${at.y})`} onClick={() => setSelected((current) => current === node.id ? "" : node.id)} onDoubleClick={() => { const ref = flowOpenable(node); if (ref) open(ref); }} role="button" tabIndex={0} aria-label={`${node.type} ${node.name}`} onKeyDown={(event) => { if (event.key === "Enter") setSelected(node.id); }}>
                <title>{[`${node.type} ${node.namespace ? `${node.namespace}/` : ""}${node.name}`, node.detail, ...node.badges, ...node.issues.map((issue) => `⚠ ${issue}`)].filter(Boolean).join("\n")}</title>
                <rect className="flow-frame" width={BOX.width} height={BOX.height} rx="8" />
                <rect className="flow-tag-bg" x="8" y="8" width={tag.length * 6.4 + 8} height="13" rx="3" />
                <text className="flow-tag" x="12" y="18">{tag}</text>
                <text className="flow-name" x={tag.length * 6.4 + 20} y="19">{node.name.length > 20 ? `${node.name.slice(0, 19)}…` : node.name}</text>
                <text className="flow-detail" x="10" y="35">{node.detail.slice(0, 32)}</text>
                <text className="flow-badges" x="10" y="46">{node.badges.join(" · ").slice(0, 34)}</text>
                {node.issues.length > 0 && <g transform={`translate(${BOX.width - 14},10)`}><circle r="6" className="flow-issue" /><text className="flow-issue-text" y="3" textAnchor="middle">{node.issues.length}</text></g>}
              </g>;
            })}
          </svg>
        </div>}
    <div className="flow-detail-bar">
      <span className="flow-info">{chosen ? <><b>{chosen.type}</b> {chosen.namespace ? `${chosen.namespace}/` : ""}{chosen.name}{chosen.detail ? ` · ${chosen.detail}` : ""}{chosen.check?.facts.length ? ` · ${chosen.check.facts.slice(0, 4).map(([label, value]) => `${label}: ${value}`).join(" · ")}` : ""}{chosen.iamRole ? ` · IAM ${chosen.iamRole}` : ""}{chosen.issues.length ? <span className="status-bad"> · {chosen.issues.join(" · ")}</span> : null}{chosenRef && <button className="link-btn" onClick={() => open(chosenRef)}>Details ›</button>}{chosen.check?.consoleUrl && <a className="link-btn" href={chosen.check.consoleUrl} target="_blank" rel="noreferrer">AWS console ↗</a>}</>
        : data ? <>{data.truncated ? "Large graph: problems and the most connected boxes first; pick a namespace for all of it. " : ""}{typeCounts.length ? typeCounts.map(([type, count]) => `${count} ${type}`).join(" · ") : "Click a box to trace its path; double-click for details."}{data.warnings.length ? ` · some objects hidden by permissions` : ""}{checks.data ? ` · AWS checked in ${checks.data.accountId} / ${checks.data.region}` : hasAws && checks.refreshing ? " · checking AWS…" : ""}</> : ""}</span>
      <span className="flow-tools"><span className="flow-legend"><i className="traffic" />traffic<i className="calls" />calls<i className="uses" />uses<i className="storage" />storage</span><button className="tiny-btn" title="Zoom out" aria-label="Zoom out" onClick={() => setScale((value) => Math.max(0.35, value - 0.15))}>−</button><button className="tiny-btn" title="Reset zoom" aria-label="Reset zoom" onClick={() => setScale(fit)}>◎</button><button className="tiny-btn" title="Zoom in" aria-label="Zoom in" onClick={() => setScale((value) => Math.min(1.8, value + 0.15))}>＋</button></span>
    </div>
  </div>;
}

// -------------------------------------------------------------- terminal ---

/** Ready-made commands per tool for the terminal's kubectl / helm / aws tabs.
 * `run: false` types the command and leaves it for the user to finish. */
export function terminalCommands(tool: string, namespace: string): { label: string; command: string; run: boolean }[] {
  const scope = namespace ? `-n ${namespace}` : "-A";
  const ns = namespace ? ` -n ${namespace}` : "";
  if (tool === "kubectl") return [
    { label: "pods", command: `kubectl get pods ${scope} -o wide`, run: true },
    { label: "workloads", command: `kubectl get deploy,sts,ds ${scope}`, run: true },
    { label: "services & ingress", command: `kubectl get svc,ingress ${scope}`, run: true },
    { label: "recent events", command: `kubectl get events ${scope} --sort-by=.lastTimestamp | tail -25`, run: true },
    { label: "top pods", command: `kubectl top pods ${scope} --sort-by=cpu | head -25`, run: true },
    { label: "nodes", command: "kubectl get nodes -o wide", run: true },
    { label: "not running", command: `kubectl get pods ${scope} --field-selector=status.phase!=Running,status.phase!=Succeeded`, run: true },
    { label: "describe pod…", command: `kubectl describe pod${ns} `, run: false },
    { label: "logs -f…", command: `kubectl logs -f --tail=100${ns} `, run: false },
    { label: "what can I do", command: `kubectl auth can-i --list${ns} | head -40`, run: true },
  ];
  if (tool === "helm") return [
    { label: "releases", command: `helm list ${namespace ? `-n ${namespace}` : "-A"}`, run: true },
    { label: "failed releases", command: "helm list -A --failed --pending", run: true },
    { label: "history…", command: `helm history${ns} `, run: false },
    { label: "values…", command: `helm get values${ns} `, run: false },
    { label: "status…", command: `helm status${ns} `, run: false },
    { label: "repos", command: "helm repo list", run: true },
  ];
  if (tool === "aws") return [
    { label: "who am I", command: "aws sts get-caller-identity", run: true },
    { label: "cluster", command: "aws eks describe-cluster --name \"$KUBEMAN_EKS_CLUSTER\" --query 'cluster.{status:status,version:version,endpoint:endpoint,access:accessConfig.authenticationMode}' --output table", run: true },
    { label: "node groups", command: "aws eks list-nodegroups --cluster-name \"$KUBEMAN_EKS_CLUSTER\" --output table", run: true },
    { label: "access entries", command: "aws eks list-access-entries --cluster-name \"$KUBEMAN_EKS_CLUSTER\" --output table", run: true },
    { label: "add-ons", command: "aws eks list-addons --cluster-name \"$KUBEMAN_EKS_CLUSTER\" --output table", run: true },
    { label: "EC2 instances", command: "aws ec2 describe-instances --filters Name=instance-state-name,Values=running --query 'Reservations[].Instances[].[InstanceId,Tags[?Key==`Name`]|[0].Value,InstanceType,PrivateIpAddress]' --output table", run: true },
    { label: "RDS", command: "aws rds describe-db-instances --query 'DBInstances[].[DBInstanceIdentifier,Engine,DBInstanceStatus,Endpoint.Address]' --output table", run: true },
    { label: "SQS queues", command: "aws sqs list-queues --output table", run: true },
  ];
  return [];
}
