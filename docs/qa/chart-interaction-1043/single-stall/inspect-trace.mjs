// Offline only. Inspect renderer mouse dispatch in a Chromium JSON trace.
// The input may contain private data. Emit only relative timings and counts.
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { gunzipSync } from 'node:zlib';

const ms = us => Math.round(us) / 1000;
const key = event => event.pid + ':' + event.tid;
const relevant = new Set([
  'EventDispatch', 'RunTask', 'TimerFire', 'RasterDecoderImpl::DoRasterCHROMIUM',
  'ProxyImpl::ScheduledActionSendBeginMainFrame', 'RenderWidgetHostImpl::ForwardMouseEvent',
  'DXGISwapChainImageBacking::Present', 'Swap throttled',
]);

// Only count time inside [start, end). Merge nested runs of the same kind.
// A missing track or an unrecorded category is unknown, not zero work.
function occupied(events, name, start, end) {
  let elapsed = 0, cursor = start, available = false;
  for (const event of events) {
    if (event.name !== name || !(event.dur > 0)) continue;
    available = true;
    if (event.ts >= end) break;
    const finish = Math.min(end, event.ts + event.dur);
    elapsed += Math.max(0, finish - Math.max(event.ts, cursor));
    cursor = Math.max(cursor, finish);
  }
  return available ? ms(elapsed) : null;
}

function summarize(start, end, main, threads) {
  const find = (name, pid) => {
    const matches = threads.filter(t => t.name === name && (pid == null || t.pid === pid));
    return matches.length === 1 ? matches[0].events : [];
  };
  const chart = find('Compositor', main.pid);
  const gpu = find('CrGpuMain');
  const browser = find('CrBrowserMain');
  const viz = find('VizCompositorThread');
  const within = e => e.ts >= start && e.ts < end;
  const offsets = (track, name) => {
    const events = track.filter(e => e.name === name);
    return events.length ? events.filter(within).map(e => ms(e.ts - start)) : null;
  };
  const sends = offsets(chart, 'ProxyImpl::ScheduledActionSendBeginMainFrame');
  const forwarded = offsets(browser, 'RenderWidgetHostImpl::ForwardMouseEvent');
  return {
    dispatchGapMs: ms(end - start),
    mainTaskMs: occupied(main.events, 'RunTask', start, end),
    graphicsTaskMs: occupied(gpu, 'RunTask', start, end),
    rasterMs: occupied(gpu, 'RasterDecoderImpl::DoRasterCHROMIUM', start, end),
    timers: offsets(main.events, 'TimerFire')?.length ?? null,
    firstForwardMs: forwarded?.[0] ?? null,
    lastBeginRequestMs: sends?.at(-1) ?? null,
    swapThrottled: offsets(viz, 'Swap throttled')?.length ?? null,
    presentCalls: offsets(gpu, 'DXGISwapChainImageBacking::Present')?.length ?? null,
  };
}

export function inspectTrace(trace) {
  const events = Array.isArray(trace) ? trace : trace?.traceEvents;
  if (!Array.isArray(events)) throw Error('Expected Chromium JSON trace events');
  const byId = new Map();
  for (const e of events) {
    if (e.name === 'thread_name' && e.args?.name) {
      byId.set(key(e), { name: e.args.name, pid: e.pid, events: [] });
    }
  }
  for (const e of events) {
    if (relevant.has(e.name) && Number.isFinite(e.ts)) byId.get(key(e))?.events.push(e);
  }
  const threads = Array.from(byId.values());
  for (const t of threads) t.events.sort((a, b) => a.ts - b.ts);
  const drags = [];
  for (const t of threads.filter(t => t.name === 'CrRendererMain')) {
    let press, last, peak, moves = 0, slow = 0;
    for (const e of t.events) {
      if (e.name !== 'EventDispatch') continue;
      const type = e.args?.data?.type;
      if (type === 'mousedown') {
        press = e.ts;
        peak = last = undefined;
        moves = slow = 0;
      } else if (press != null && type === 'mousemove') {
        moves++;
        if (last != null) {
          const gap = e.ts - last;
          if (gap > 50_000) slow++;
          if (!peak || gap > peak.gap) peak = { gap, start: last, end: e.ts };
        }
        last = e.ts;
      } else if (press != null && type === 'mouseup') {
        if (peak) drags.push({
          moves, gapsAbove50: slow, peakStartMs: ms(peak.start - press),
          ...summarize(peak.start, peak.end, t, threads),
        });
        press = undefined;
      }
    }
  }
  return drags;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (process.argv.length !== 3) throw Error('Usage: node inspect-trace.mjs trace.json[.gz]');
  const bytes = readFileSync(process.argv[2]);
  const json = bytes[0] === 31 && bytes[1] === 139 ? gunzipSync(bytes) : bytes;
  const drags = inspectTrace(JSON.parse(json.toString('utf8')));
  if (!drags.length) throw Error('No complete drag with at least two moves. Check EventDispatch and thread_name coverage.');
  console.log(JSON.stringify(drags, null, 2));
}
