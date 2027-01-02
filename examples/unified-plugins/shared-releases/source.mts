/** Paired example for a public field. All consumer checks stay in the host. */
import { readFileSync } from "node:fs";
import { serveSeries, type Observation } from "./candlescope.mts";

type Releases = { source: string; asset: string; revisions: Observation[] };
const histories: Releases[] = JSON.parse(readFileSync(new URL("./releases.json", import.meta.url), "utf8"));

await serveSeries("source", (source, asset) => {
  const ledger = histories.find(item => item.source === source && item.asset === asset);
  if (!ledger) return [];
  return ledger.revisions.map(({ eventTimeMs, availableAtMs, revision, values }) =>
    ({ eventTimeMs, availableAtMs, revision, values }));
});
