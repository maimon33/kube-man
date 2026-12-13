"use client";

import { useEffect, useMemo, useState } from "react";

import { type User, api, can } from "./api";
import { useClusterData } from "./clusterData";

export type AuditEntry = {
  id: number; at: number; actor: string | null; action: string; target: string | null; detail: Record<string, unknown> | null;
  source: string; outcome: "ok" | "failed" | "denied"; cluster: string; ip: string;
};
type S3Settings = { enabled: boolean; bucket: string; prefix: string; region: string; credentialId: string; intervalMinutes: number };
type S3Status = { lastShippedId: number; lastShippedAt: number; lastObject: string; lastError: string; lastAttemptAt: number; shippedTotal: number };
export type AuditStats = {
  count: number; oldestAt: number; dbBytes: number; s3Pending: number; actors: string[]; clusters: string[];
  settings: { retentionDays: number; s3: S3Settings; s3Status: S3Status };
};
type CredentialOption = { id: string; name: string; status: string };

const CATEGORIES: [string, string][] = [["", "All"], ["kubernetes", "Kubernetes changes"], ["connections", "Connections & access"], ["credentials", "AWS credentials"], ["signin", "Sign-ins"], ["access", "Members & roles"], ["settings", "Settings"]];
const PERIODS: [string, string, number][] = [["24h", "Last 24 hours", 86400], ["7d", "Last 7 days", 7 * 86400], ["30d", "Last 30 days", 30 * 86400], ["all", "Any time", 0]];
const LABELS: Record<string, string> = {
  "login": "Signed in", "login.denied": "Sign-in denied", "logout": "Signed out", "system.initialized": "System initialized",
  "user.invited": "Invited member", "user.autoprovisioned": "Auto-created member", "user.role_changed": "Changed role",
  "user.status_changed": "Changed status", "user.removed": "Removed member", "role.created": "Created role", "role.updated": "Updated role", "role.deleted": "Deleted role",
  "k8s.restart": "Restarted", "k8s.scale": "Scaled", "k8s.rollback": "Rolled back", "k8s.delete": "Deleted pod", "k8s.run": "Ran CronJob now",
  "k8s.apply": "Edited YAML", "k8s.restore": "Restored version", "k8s.node.cordon": "Cordoned node", "k8s.node.uncordon": "Uncordoned node", "k8s.node.drain": "Drained node",
  "connection.saved": "Saved cluster connection", "connection.removed": "Removed cluster connection", "connection.refreshed": "Re-read cluster from AWS",
  "access.granted": "Granted cluster access", "credentials.saved": "Added AWS credentials", "credentials.renewed": "Renewed AWS credentials",
  "credentials.removed": "Removed AWS credentials", "aws.discovery": "Ran EKS discovery", "settings.audit_changed": "Changed audit settings",
};

export function actionLabel(action: string) {
  return LABELS[action] ?? action.replace(/[._]/g, " ");
}

function when(at: number) {
  const seconds = Math.max(0, Date.now() / 1000 - at);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return new Date(at * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function bytes(value: number | null | undefined) {
  if (value === null || value === undefined) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value, unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit++; }
  return `${size >= 10 || unit === 0 ? Math.round(size) : size.toFixed(1)} ${units[unit]}`;
}

function sinceFor(period: string) {
  const seconds = PERIODS.find(([id]) => id === period)?.[2] ?? 0;
  return seconds ? Math.floor(Date.now() / 1000) - seconds : 0;
}

/** Every change made through KubeMan: search, filter, expand, export. */
export function AuditPanel({ stats }: { stats: AuditStats | null }) {
  const [category, setCategory] = useState("");
  const [outcome, setOutcome] = useState("");
  const [actor, setActor] = useState("");
  const [cluster, setCluster] = useState("");
  const [period, setPeriod] = useState("7d");
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const [pages, setPages] = useState<{ key: string; events: AuditEntry[]; next: number | null; error: string } | null>(null);
  const [open, setOpen] = useState<number | null>(null);
  const [revision, setRevision] = useState(0);

  const filters = useMemo(() => {
    const params = new URLSearchParams();
    if (category) params.set("category", category);
    if (outcome) params.set("outcome", outcome);
    if (actor) params.set("actor", actor);
    if (cluster) params.set("cluster", cluster);
    if (query) params.set("q", query);
    const since = sinceFor(period);
    if (since) params.set("since", String(since));
    return params.toString();
  }, [category, outcome, actor, cluster, query, period]);
  const key = `${filters}#${revision}`;

  useEffect(() => {
    let cancelled = false;
    api<{ events: AuditEntry[]; nextBefore: number | null }>(`/api/audit?limit=100&${filters}`)
      .then((result) => { if (!cancelled) setPages({ key, events: result.events, next: result.nextBefore, error: "" }); })
      .catch((failure: Error) => { if (!cancelled) setPages({ key, events: [], next: null, error: failure.message }); });
    return () => { cancelled = true; };
  }, [filters, key]);

  const current = pages && pages.key === key ? pages : null;
  async function more() {
    if (!current?.next) return;
    const result = await api<{ events: AuditEntry[]; nextBefore: number | null }>(`/api/audit?limit=100&before=${current.next}&${filters}`);
    setPages({ ...current, events: [...current.events, ...result.events], next: result.nextBefore });
  }

  return <div className="audit-panel">
    <div className="audit-filters">
      <form className="audit-search" onSubmit={(event) => { event.preventDefault(); setQuery(text.trim()); }}>
        <input className="admin-search" placeholder="Search user, object, cluster, detail…" value={text} onChange={(event) => setText(event.target.value)} onBlur={() => setQuery(text.trim())} />
      </form>
      <select value={period} onChange={(event) => setPeriod(event.target.value)} aria-label="Period">{PERIODS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select>
      <select value={outcome} onChange={(event) => setOutcome(event.target.value)} aria-label="Outcome"><option value="">Any outcome</option><option value="ok">Succeeded</option><option value="failed">Failed</option><option value="denied">Denied</option></select>
      <select value={actor} onChange={(event) => setActor(event.target.value)} aria-label="User"><option value="">Anyone</option>{(stats?.actors ?? []).map((item) => <option key={item}>{item}</option>)}</select>
      {(stats?.clusters.length ?? 0) > 0 && <select value={cluster} onChange={(event) => setCluster(event.target.value)} aria-label="Cluster"><option value="">Any cluster</option>{stats!.clusters.map((item) => <option key={item}>{item}</option>)}</select>}
      <span className="audit-export"><a className="secondary" href={`/api/audit/export?format=csv&${filters}`} download>CSV</a><a className="secondary" href={`/api/audit/export?format=jsonl&${filters}`} download>JSONL</a><button className="tiny-btn" title="Refresh" aria-label="Refresh" onClick={() => setRevision((value) => value + 1)}>↻</button></span>
    </div>
    <div className="view-chips audit-chips">{CATEGORIES.map(([id, label]) => <button key={id} className={category === id ? "active" : ""} onClick={() => setCategory(id)}>{label}</button>)}</div>
    {current?.error && <div className="access-error">{current.error}</div>}
    <div className="audit-list">
      {!current ? <div className="access-empty">Loading…</div> : !current.events.length ? <div className="access-empty">No events match.</div>
        : current.events.map((event) => <div key={event.id} className={`audit-entry ${event.outcome} ${open === event.id ? "open" : ""}`}>
          <button className="audit-line" onClick={() => setOpen((value) => value === event.id ? null : event.id)}>
            <time title={new Date(event.at * 1000).toLocaleString()}>{when(event.at)}</time>
            <span className="audit-actor" title={event.actor ?? "system"}>{event.actor ?? "system"}</span>
            <strong>{actionLabel(event.action)}</strong>
            <span className="audit-target" title={event.target ?? ""}>{event.target || "—"}</span>
            <span className="audit-tags">{event.cluster && <i className="audit-cluster">{event.cluster}</i>}{event.outcome !== "ok" && <i className={`audit-outcome ${event.outcome}`}>{event.outcome}</i>}</span>
          </button>
          {open === event.id && <AuditDetail event={event} />}
        </div>)}
      {current?.next && <button className="secondary audit-more" onClick={() => more().catch(() => undefined)}>Load older events</button>}
    </div>
  </div>;
}

function AuditDetail({ event }: { event: AuditEntry }) {
  const detail = event.detail ?? {};
  const diff = typeof detail.diff === "string" ? detail.diff : "";
  const rest = Object.entries(detail).filter(([name]) => name !== "diff");
  return <div className="audit-detail">
    <dl className="fact-grid">
      <div><dt>When</dt><dd>{new Date(event.at * 1000).toLocaleString()}</dd></div>
      <div><dt>Who</dt><dd>{event.actor ?? "system"}{event.ip ? ` · ${event.ip}` : ""}</dd></div>
      <div><dt>Action</dt><dd><code>{event.action}</code></dd></div>
      <div><dt>Source</dt><dd>{event.source === "cluster" ? "Cluster service" : "Identity service"} · event #{event.id}</dd></div>
      {rest.map(([name, value]) => <div key={name}><dt>{name}</dt><dd className={name === "error" ? "status-bad" : ""}>{typeof value === "object" ? JSON.stringify(value) : String(value)}</dd></div>)}
    </dl>
    {diff && <DiffView diff={diff} />}
  </div>;
}

/** A unified diff with added and removed lines coloured. */
export function DiffView({ diff }: { diff: string }) {
  return <pre className="diff-view">{diff.split("\n").map((line, index) => <div key={index} className={line.startsWith("+++") || line.startsWith("---") ? "diff-file" : line.startsWith("@@") ? "diff-hunk" : line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-del" : ""}>{line || " "}</div>)}</pre>;
}

/** Retention and the S3 archive. */
export function AuditSettings({ user, stats, credentials, reload, notify }: { user: User; stats: AuditStats | null; credentials: CredentialOption[]; reload: () => void; notify: (message: string) => void }) {
  const editable = can(user, "settings:manage");
  const saved = stats?.settings;
  const [draft, setDraft] = useState<{ retentionDays: number; s3: S3Settings } | null>(null);
  const form = draft ?? (saved ? { retentionDays: saved.retentionDays, s3: saved.s3 } : null);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  if (!form || !saved) return <div className="access-empty">Loading settings…</div>;
  const s3 = form.s3;
  const change = (patch: Partial<S3Settings>) => setDraft({ ...form, s3: { ...s3, ...patch } });
  const dirty = Boolean(draft) && JSON.stringify(draft) !== JSON.stringify({ retentionDays: saved.retentionDays, s3: saved.s3 });

  async function run(name: string, work: () => Promise<string>) {
    setBusy(name); setMessage(null);
    try { const text = await work(); setMessage({ ok: true, text }); }
    catch (failure) { setMessage({ ok: false, text: failure instanceof Error ? failure.message : `${name} failed` }); }
    finally { setBusy(""); }
  }
  const save = () => run("save", async () => {
    await api("/api/settings/audit", { method: "PATCH", body: form });
    setDraft(null); reload(); notify("Audit settings saved");
    return "Saved.";
  });
  const test = () => run("test", async () => {
    const result = await api<{ object: string }>("/_km/aws/audit/s3-test", { method: "POST", body: { bucket: s3.bucket, prefix: s3.prefix, region: s3.region, credentialId: s3.credentialId } });
    return `Wrote ${result.object}. KubeMan can write to this bucket.`;
  });
  const shipNow = () => run("ship", async () => {
    const result = await api<{ shipped: number; object?: string; error?: string; reason?: string }>("/_km/aws/audit/ship-now", { method: "POST", body: {} });
    reload();
    if (result.error) throw new Error(result.error);
    return result.shipped ? `Uploaded ${result.shipped} events to ${result.object}` : `Nothing uploaded (${result.reason}).`;
  });
  const status = saved.s3Status;
  const retentionOptions = [30, 90, 180, 365, 730, 1095, 0];

  return <div className="audit-settings">
    <section>
      <h3>Keep events in KubeMan</h3>
      <div className="setting-row">
        <select disabled={!editable} value={form.retentionDays} onChange={(event) => setDraft({ ...form, retentionDays: Number(event.target.value) })}>
          {[...new Set([...retentionOptions, form.retentionDays])].map((days) => <option key={days} value={days}>{days === 0 ? "Forever" : days >= 365 && days % 365 === 0 ? `${days / 365} year${days > 365 ? "s" : ""}` : `${days} days`}</option>)}
        </select>
        <p>{stats!.count.toLocaleString()} events · {bytes(stats!.dbBytes)} database{stats!.oldestAt ? ` · oldest ${new Date(stats!.oldestAt * 1000).toLocaleDateString()}` : ""}. Older events are removed hourly{s3.enabled ? ", but only after they are in S3" : ""}.</p>
      </div>
    </section>
    <section>
      <h3><label className="check"><input type="checkbox" disabled={!editable} checked={s3.enabled} onChange={(event) => change({ enabled: event.target.checked })} />Archive to S3</label></h3>
      <div className="s3-grid">
        <label>Bucket<input disabled={!editable} value={s3.bucket} onChange={(event) => change({ bucket: event.target.value.trim() })} placeholder="acme-audit-logs" spellCheck={false} /></label>
        <label>Prefix<input disabled={!editable} value={s3.prefix} onChange={(event) => change({ prefix: event.target.value })} placeholder="kubeman/audit/" spellCheck={false} /></label>
        <label>Region<input disabled={!editable} value={s3.region} onChange={(event) => change({ region: event.target.value.trim() })} placeholder="eu-central-1" spellCheck={false} /></label>
        <label>Upload as<select disabled={!editable} value={s3.credentialId} onChange={(event) => change({ credentialId: event.target.value })}><option value="">The server’s own AWS identity</option>{credentials.map((item) => <option key={item.id} value={item.id}>{item.name}{item.status === "expired" ? " (expired)" : ""}</option>)}</select></label>
        <label>Every<select disabled={!editable} value={s3.intervalMinutes} onChange={(event) => change({ intervalMinutes: Number(event.target.value) })}>{[5, 15, 60, 360, 1440].map((minutes) => <option key={minutes} value={minutes}>{minutes < 60 ? `${minutes} minutes` : minutes === 60 ? "hour" : minutes === 1440 ? "day" : `${minutes / 60} hours`}</option>)}</select></label>
      </div>
      <p className="field-note">Each upload is one JSON-lines object: <code>{s3.prefix || ""}YYYY/MM/DD/&lt;time&gt;-&lt;first id&gt;-&lt;last id&gt;.jsonl</code>, encrypted (SSE-S3). The identity needs <code>s3:PutObject</code> on that prefix. How long S3 keeps them is the bucket’s lifecycle rule (add Object Lock for tamper-proof retention).</p>
      {saved.s3.enabled && <div className={`s3-status ${status.lastError ? "bad" : ""}`}>
        {status.lastShippedAt ? <span>Last upload {when(status.lastShippedAt)} · {status.shippedTotal.toLocaleString()} events so far · <code>{status.lastObject}</code></span> : <span>Nothing uploaded yet.</span>}
        <span>{stats!.s3Pending.toLocaleString()} event{stats!.s3Pending === 1 ? "" : "s"} waiting for the next upload.</span>
        {status.lastError && <span className="status-bad">Last attempt failed {when(status.lastAttemptAt)}: {status.lastError}</span>}
      </div>}
    </section>
    {message && <div className={message.ok ? "credset-summary" : "access-error"}><span>{message.text}</span></div>}
    {editable ? <div className="setting-actions">
      <button className="secondary" disabled={Boolean(busy) || !s3.bucket} onClick={test}>{busy === "test" ? "Writing test object…" : "Test write"}</button>
      {saved.s3.enabled && <button className="secondary" disabled={Boolean(busy)} onClick={shipNow}>{busy === "ship" ? "Uploading…" : "Upload now"}</button>}
      <button className="primary" disabled={Boolean(busy) || !dirty} onClick={save}>{busy === "save" ? "Saving…" : "Save"}</button>
    </div> : <p className="field-note">Changing these needs the “Change system-wide settings” permission.</p>}
  </div>;
}

/** Audit stats for the admin page (count, retention, S3 state). */
export function useAuditStats(enabled: boolean, revision: number) {
  return useClusterData<AuditStats>(enabled ? "/api/audit/stats" : "", 60000, revision);
}
