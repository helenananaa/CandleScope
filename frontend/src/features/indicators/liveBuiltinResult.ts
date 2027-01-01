import type { IndicatorColorPoint, IndicatorPayloadEnvelope, IndicatorValuePoint } from "./indicatorTypes.js";

type Point = IndicatorValuePoint | IndicatorColorPoint;

// Provenance only. Never look up a result by series, title or input identity.
// A caller can freeze an array while its points are still mutable.
const ownedPoints = new WeakSet<readonly unknown[]>();

export function isOwnedBuiltinPoints(data: readonly unknown[]): boolean {
  return ownedPoints.has(data);
}

function simplePoints(points: Point[], field: "value" | "color"): boolean {
  for (const point of points) {
    if (!point || !Number.isFinite(point.time)
      || (field === "value" ? !Number.isFinite(point.value) : typeof point.color !== "string")
      || !Object.hasOwn(point, "time") || !Object.hasOwn(point, field)) return false;
    // Avoid allocating a key array for every historical point.
    for (const key in point) {
      if (key !== "time" && key !== field) return false;
    }
  }
  return true;
}

function copyPoints<T extends Point>(source: T[], counterpart?: T[]): T[] {
  if (counterpart && counterpart.length === source.length && source.every((point, i) => {
    const other = counterpart[i]!;
    return Object.is(point.time, other.time) && Object.is(point.value, other.value) && point.color === other.color;
  })) return counterpart;

  const data = source.map(point => {
    const copy = { ...point };
    Object.freeze(copy);
    return copy;
  });
  ownedPoints.add(Object.freeze(data));
  return data;
}

/**
 * Live builtins arrive from the validated HTTP parser or the local incremental
 * projector. Both describe the same plots twice. Keep metadata independent
 * and share only exact scalar point sequences within this one publication.
 */
export function cloneLiveBuiltinResult(payload: IndicatorPayloadEnvelope): IndicatorPayloadEnvelope {
  if (payload.ok !== true
    || payload.lines.some(line => !simplePoints(line.data, "value")
      || (line.colorData && !simplePoints(line.colorData, "color")))
    || payload.series.some(s => !simplePoints(s.data, "value")
      || (s.style.colorData && !simplePoints(s.style.colorData, "color")))) {
    return structuredClone(payload);
  }

  // Keep the normal structured clone for all fields except the arrays we
  // copy and freeze below. Never change or freeze the producer's objects.
  const owned = structuredClone<IndicatorPayloadEnvelope>({
    ...payload,
    lines: payload.lines.map(line => ({
      ...line, data: [], ...(line.colorData ? { colorData: [] } : {}),
    })),
    series: payload.series.map(s => ({
      ...s, data: [], style: s.style.colorData ? { ...s.style, colorData: [] } : s.style,
    })),
  });

  payload.lines.forEach((line, i) => {
    const target = owned.lines[i]!;
    target.data = copyPoints(line.data);
    if (line.colorData) target.colorData = copyPoints(line.colorData);
  });
  payload.series.forEach((series, i) => {
    const target = owned.series[i]!;
    const line = owned.lines[i];
    const title = line?.name ?? line?.title;
    const samePlot = title && title === series.style.title ? line : undefined;
    target.data = copyPoints(series.data, samePlot?.data);
    if (series.style.colorData) {
      target.style.colorData = copyPoints(series.style.colorData, samePlot?.colorData ?? undefined);
    }
  });
  return owned;
}
