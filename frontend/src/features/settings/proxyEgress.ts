import { useEffect, useEffectEvent, useRef, useState } from "react";
import { probeProxyEgress, type ProxyRouteConfig } from "../../services/api.js";

export function newProxyRoute(): ProxyRouteConfig {
  const id = crypto.randomUUID();
  return { id, name: "", url: "", egress_group: manualGroup(id), enabled: true,
    exchanges: [], max_concurrency: 4, max_ws_subscriptions: 64 };
}

function manualGroup(id: string) {
  return "exit_" + id.replaceAll("-", "").slice(0, 12);
}

function ready(route: ProxyRouteConfig) {
  if (!route.enabled) return false;
  if (route.url.startsWith("mihomo://")) return true;
  return /^https?:\/\/(?:[^/\s]+@)?(?:\[[^\]]+\]|[^:/\s]+):\d+\/?$/i.test(route.url.trim());
}

interface Probe {
  routes: Pick<ProxyRouteConfig, "id" | "url">[];
  targets: string[];
}

/** Existing and manually edited routes are anchors, never targets. Ignore late
 * results for deleted, disabled or re-addressed routes. */
export function assignEgressGroups(routes: ProxyRouteConfig[], probe: Probe, groups: string[][], manual: Set<string>) {
  const current = routes.filter(r => r.enabled && probe.routes.some(p => p.id === r.id && p.url === r.url));
  const targets = new Set(probe.targets.filter(id => !manual.has(id) && current.some(r => r.id === id)));
  const assigned = new Map<string, string>();
  for (const group of groups) {
    const members = current.filter(r => group.includes(r.id));
    const anchors = new Set(members.filter(r => !targets.has(r.id)).map(r => r.egress_group));
    // Two explicit groups for the same IP require a user decision.
    if (anchors.size > 1) continue;
    const name = anchors.values().next().value ?? members[0]?.egress_group;
    if (!name) continue;
    for (const r of members) if (targets.has(r.id)) assigned.set(r.id, name);
  }
  return {
    routes: routes.map(r => assigned.has(r.id) ? { ...r, egress_group: assigned.get(r.id)! } : r),
    failed: [...targets].filter(id => !assigned.has(id)),
  };
}

export function useProxyEgress(routes: ProxyRouteConfig[], saved: ProxyRouteConfig[], onChange?: (next: ProxyRouteConfig[]) => void) {
  const manual = useRef(new Set<string>());
  const editedAddresses = useRef(new Set<string>());
  const [job, setJob] = useState<Probe | null>(null);
  const [failed, setFailed] = useState<string[]>([]);

  function start(next: ProxyRouteConfig[], ids: string[]) {
    const eligible = next.filter(ready);
    const targets = eligible.filter(r => ids.includes(r.id) && !saved.some(s => s.id === r.id)
      && !manual.current.has(r.id));
    if (!onChange || !targets.length) return;
    const pending = new Set([...targets.map(r => r.id), ...(job?.targets ?? [])]);
    setJob({ routes: eligible.map(({ id, url }) => ({ id, url })), targets: [...pending] });
  }

  const finish = useEffectEvent((probe: Probe, groups: string[][]) => {
    const result = assignEgressGroups(routes, probe, groups, manual.current);
    setFailed(previous => [...previous.filter(id => !probe.targets.includes(id)), ...result.failed]);
    if (result.routes.some((r, i) => r.egress_group !== routes[i]?.egress_group)) onChange?.(result.routes);
    setJob(null);
  });
  useEffect(() => {
    if (!job) return;
    const controller = new AbortController();
    const complete = (groups: string[][]) => { if (!controller.signal.aborted) finish(job, groups); };
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(25_000)]);
    void probeProxyEgress(job.routes, signal).then(complete, () => complete([]));
    return () => controller.abort();
  }, [job]);

  return {
    checking: job !== null,
    failed,
    importRoutes(next: ProxyRouteConfig[]) {
      onChange?.(next);
      start(next, next.filter(r => !routes.some(old => old.id === r.id)).map(r => r.id));
    },
    checkAddress(id: string) {
      if (editedAddresses.current.delete(id)) start(routes, [id]);
    },
    edit(route: ProxyRouteConfig, patch: Partial<ProxyRouteConfig>) {
      if (patch.egress_group !== undefined) manual.current.add(route.id);
      if (patch.url !== undefined || patch.egress_group !== undefined) {
        setFailed(previous => previous.filter(id => id !== route.id));
      }
      if (patch.url !== undefined && !manual.current.has(route.id) && !saved.some(r => r.id === route.id)) {
        editedAddresses.current.add(route.id);
        return { ...patch, egress_group: manualGroup(route.id) };
      }
      return patch;
    },
  };
}
