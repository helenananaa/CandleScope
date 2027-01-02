/** Read-only event drawings, independent of user drawings and the price scale. */
import type { ExternalMarkerSnapshot, ExternalMarkerSource, ExternalSeriesMarker } from "../../chart-adapter/externalMarkerSource.js";
import { createIntervalTimeline } from "../../utils/intervalTimeline.js";
import type { SeriesWindowView } from "../market-data/window/seriesWindowView.js";
import type { ReleaseEvent } from "./calendarEvents.js";
import type { EventLayer } from "./presentationCatalog.js";

export type DrawingSet = { layer: EventLayer; events: ReleaseEvent[] };
type Series = Pick<SeriesWindowView, "axisRevision" | "snapshot" | "subscribe">;
type Drawings = ExternalMarkerSource & { update(items: DrawingSet[]): void };

export function calendarMarkers(series: Series, interval: string, select: (layer: EventLayer, eventId: string) => void): Drawings {
  const listeners = new Set<() => void>();
  const timeline = createIntervalTimeline(interval);
  let groups: DrawingSet[] = [];
  let axis = -1, changed = true;
  let snapshot: ExternalMarkerSnapshot = { markers: [], revision: 0 };
  const targets = new Map<string, { layer: EventLayer; eventId: string }>();
  function getSnapshot() {
    if (!changed && axis === Number(series.axisRevision)) return snapshot;
    changed = false;
    axis = Number(series.axisRevision);
    targets.clear();
    const markers: ExternalSeriesMarker[] = [];
    if (timeline && groups.length) {
      const bars = series.snapshot();
      for (const { layer, events } of groups) {
        for (const event of events) {
          if (event.status !== "published") continue;
          // Find the greatest actual open <= the event. Requiring the candle's
          // own exclusive end also handles non-midnight datasets and gaps.
          let lo = 0, hi = bars.length;
          while (lo < hi) {
            const mid = (lo + hi) >>> 1;
            if (Number(bars[mid]?.time) * 1000 <= event.displayTimeMs) lo = mid + 1;
            else hi = mid;
          }
          const bar = bars[lo - 1];
          if (!bar) continue;
          const end = timeline.end(bar.time);
          if (end === null || event.displayTimeMs >= end * 1000) continue;
          const id = ["event", layer.pluginId, layer.id, layer.source.instanceId, event.eventId].join(":");
          targets.set(id, { layer, eventId: event.eventId });
          const label = layer.text === "title" ? event.title : event.value === null ? "—" : String(event.value);
          const chars = [...label];
          markers.push({ id, time: bar.time, position: layer.position, shape: layer.shape, color: layer.color,
            text: chars.length <= 24 ? label : chars.slice(0, 23).join("") + "…", size: 1 });
        }
      }
    }
    snapshot = { markers, revision: snapshot.revision + 1 };
    return snapshot;
  }
  return {
    getSnapshot,
    update(items) {
      if (items.length === groups.length && items.every((item, i) =>
        item.layer === groups[i]?.layer && item.events === groups[i]?.events)) return;
      groups = items;
      changed = true;
      listeners.forEach(listener => listener());
    },
    subscribe(listener) {
      listeners.add(listener);
      let current = Number(series.axisRevision);
      const stop = series.subscribe(() => {
        if (current !== Number(series.axisRevision)) {
          current = Number(series.axisRevision);
          listener();
        }
      });
      return () => { stop(); listeners.delete(listener); };
    },
    activate(id) {
      getSnapshot();
      const target = targets.get(id);
      if (!target) return false;
      select(target.layer, target.eventId);
      return true;
    },
  };
}
