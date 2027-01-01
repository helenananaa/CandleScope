/** The same input and UTC boundaries as the Python example. */
import { readFileSync } from "node:fs";
import { serveSeries } from "./candlescope.mts";

const day = 86_400_000;
const scores: Record<string, (number | null)[]> = JSON.parse(
  readFileSync(new URL("./activity.json", import.meta.url), "utf8")
);

await serveSeries("source", (source, asset) => {
  if (source !== "scores" || !Object.hasOwn(scores, asset)) return [];
  const end = Math.floor(Date.now() / day) * day;
  return scores[asset]!.map((score, i, values) => {
    const ts = end - (values.length - 1 - i) * day;
    return { eventTimeMs: ts, availableAtMs: ts, revision: 1, values: { score } };
  });
});
