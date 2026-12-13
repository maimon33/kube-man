"use client";

import { useEffect, useState } from "react";

import { ApiError, api } from "./api";

/** Poll a JSON view while it is on screen. State is keyed by URL, so switching
 * cluster or namespace never shows the previous one's data. */
export function useClusterData<T>(url: string, intervalMs: number, revision: number) {
  const [state, setState] = useState<{ url: string; data: T | null; error: string; details: Record<string, unknown>; at: number; pending: boolean }>({ url: "", data: null, error: "", details: {}, at: 0, pending: false });
  useEffect(() => {
    if (!url) return;
    let cancelled = false;
    const load = () => {
      if (document.hidden) return;
      setState((current) => ({ ...current, pending: true }));
      api<T>(url)
        .then((data) => { if (!cancelled) setState({ url, data, error: "", details: {}, at: Date.now(), pending: false }); })
        .catch((failure) => {
          if (cancelled) return;
          setState((current) => ({
            url, data: current.url === url ? current.data : null, at: Date.now(), pending: false,
            error: failure instanceof Error ? failure.message : "Request failed",
            details: failure instanceof ApiError ? failure.details : {},
          }));
        });
    };
    // Deferred so the first request starts outside the effect body.
    const first = window.setTimeout(load, 0);
    const timer = intervalMs > 0 ? window.setInterval(load, intervalMs) : undefined;
    const onVisible = () => { if (!document.hidden) load(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => { cancelled = true; window.clearTimeout(first); window.clearInterval(timer); document.removeEventListener("visibilitychange", onVisible); };
  }, [url, intervalMs, revision]);
  const current = state.url === url;
  return {
    data: current ? state.data : null, error: current ? state.error : "", details: current ? state.details : {},
    loading: Boolean(url) && !current, refreshing: Boolean(url) && state.pending, at: current ? state.at : 0,
  };
}

export /** "42s", "5m", "3h", "12d" since an ISO time. */
function ago(iso: string) {
  const seconds = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (!iso || Number.isNaN(seconds)) return "—";
  return seconds < 60 ? `${seconds}s` : seconds < 3600 ? `${Math.floor(seconds / 60)}m` : seconds < 86400 ? `${Math.floor(seconds / 3600)}h` : `${Math.floor(seconds / 86400)}d`;
}
