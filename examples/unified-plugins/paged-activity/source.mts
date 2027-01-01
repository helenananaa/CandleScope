import { servePages, type Observation } from "./candlescope.mts";

const dayMs = 86400000, lagMs = 30600000;
await servePages("source", (_id, request) => {
  const published = Math.floor((request.asOfMs - lagMs) / dayMs);
  const since = Number(request.since ?? -1);
  if (since > published) return { error: "CHECKPOINT_EXPIRED" };
  const first = Math.max(since + 1, Math.ceil(request.startMs / dayMs));
  const last = Math.min(Math.floor(request.endMs / dayMs), published);
  const offset = Number(request.cursor ?? 0);
  const observations: Observation[] = [];
  for (let day = first + offset; day <= last && observations.length < request.limit; day++) {
    const score = (day * 7 + (request.asset === "ETH" ? 9 : 0)) % 101;
    observations.push({ eventTimeMs: day * dayMs, availableAtMs: day * dayMs + lagMs, revision: 1,
      values: { count: score * 3, score: day % 11 ? score : null } });
  }
  const resume = offset + observations.length;
  return { observations, checkpoint: String(published), nextCursor: first + resume <= last ? String(resume) : null };
});
