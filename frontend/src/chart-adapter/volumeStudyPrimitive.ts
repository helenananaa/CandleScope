import type { ISeriesPrimitive, IPrimitivePaneRenderer, SeriesAttachedParameter } from "lightweight-charts";
import type { ChartTime } from "./chartAdapterTypes.js";
import type { DisplayRow } from "../features/chart-representation/chartRepresentationTypes.js";
import type { IndicatorDefinition } from "../features/indicators/indicatorTypes.js";
import {
  footprintBuckets,
  visibleSessionGroups,
  visibleVolumeRows,
  volumeProfile,
  type FootprintFeed,
} from "../features/indicators/studyVolume.js";
import { studyPalette, studyOptions, studySpec } from "../features/indicators/studyCatalog.js";
import type { IndicatorColorPreview } from "../features/indicators/indicatorAppearance.js";
import { getLocale } from "../i18n/index.js";

export class VolumeStudyPrimitive implements ISeriesPrimitive<ChartTime> {
  private surface: SeriesAttachedParameter<ChartTime> | null = null;
  private studies: IndicatorDefinition[] = [];
  private feed: FootprintFeed | undefined;
  private release: (() => void) | undefined;
  private preview: IndicatorColorPreview | null = null;
  private readonly renderer: IPrimitivePaneRenderer = {
    draw: (target) =>
      target.useMediaCoordinateSpace(({ context, mediaSize }) => this.draw(context, mediaSize.width)),
  };
  private readonly view = { zOrder: () => "top" as const, renderer: () => this.renderer };
  constructor(
    private readonly readRows: () => readonly DisplayRow[],
    private readonly interval: number,
  ) {}
  paneViews() {
    return [this.view];
  }
  attached(surface: SeriesAttachedParameter<ChartTime>) {
    this.surface = surface;
    surface.requestUpdate();
  }
  detached() {
    this.release?.();
    this.release = undefined;
    this.surface = null;
  }
  update(items: IndicatorDefinition[], feed?: FootprintFeed) {
    const preview = this.preview;
    if (preview && !items.some((item) => item.id === preview.id && item.params?.[preview.key] !== preview.color))
      this.preview = null;
    this.studies = items;
    if (this.feed !== feed) {
      this.release?.();
      this.feed = feed;
      this.release = feed?.subscribe?.(() => this.surface?.requestUpdate());
    }
    this.surface?.requestUpdate();
  }
  recolor(item: IndicatorColorPreview, restore: boolean) {
    if (!this.studies.some((study) => study.id === item.id)) return;
    this.preview = restore ? null : item;
    this.surface?.requestUpdate();
  }
  private draw(ctx: CanvasRenderingContext2D, width: number) {
    if (!this.surface) return;
    const time = this.surface.chart.timeScale();
    const y = (price: number) => this.surface!.series.priceToCoordinate(price);
    const rows = this.readRows();
    const x = (row: DisplayRow) => time.timeToCoordinate(row.time);
    const viewport = time.getVisibleLogicalRange();
    if (!viewport || !rows.length) return;
    const spacing = time.options().barSpacing;
    // Resolve by axis time, not array offsets (the chart can have whitespace).
    const visible = visibleVolumeRows(rows, x, width, spacing);
    if (!visible.length) return;
    const zh = getLocale().startsWith("zh");
    ctx.save();
    try {
      let tagY = 48;
      for (const item of this.studies) {
        const spec = studySpec(item);
        if (!spec) continue;
        const params =
          this.preview?.id === item.id ? { ...item.params, [this.preview.key]: this.preview.color } : item.params;
        const palette = studyPalette(spec, params);
        const options = studyOptions(spec, params);
        const count = Number(options.bins);
        ctx.font = "11px system-ui";
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillStyle = palette[0]!;
        if (spec.code === "FOOTPRINT") {
          const trades = this.feed?.read() ?? [];
          const buckets = footprintBuckets(visible, trades, this.interval, count);
          ctx.fillText(
            !buckets.size
              ? zh
                ? "足迹 · 当前区间暂无逐笔成交"
                : "Footprint · No trades in view"
              : zh
                ? "足迹 · 已观测成交 · 卖 × 买"
                : "Footprint · Observed sells × buys",
            width - 10,
            tagY,
          );
          tagY += 16;
          for (const [i, b] of buckets) {
            const px = x(visible[i]!);
            if (px == null) continue;
            const half = Math.max(1, Math.min(75, spacing * 0.47)),
              max = Math.max(...b.buy, ...b.sell);
            for (let j = 0; j < count; j++) {
              const top = y(b.low + (j + 1) * b.step),
                bottom = y(b.low + j * b.step);
              if (top == null || bottom == null) continue;
              const height = Math.max(1, Math.abs(top - bottom) - 1);
              for (const side of ["sell", "buy"] as const) {
                const qty = b[side][j]!;
                if (qty === 0) continue;
                ctx.fillStyle = palette[side === "buy" ? 0 : 1]!;
                ctx.globalAlpha = 0.35 + (0.6 * qty) / max;
                ctx.fillRect(side === "buy" ? px : px - half, Math.min(top, bottom), half, height);
                ctx.globalAlpha = 1;
                if (half >= 29 && height >= 12) {
                  ctx.fillStyle = "#fff";
                  ctx.textAlign = "center";
                  ctx.font = "10px monospace";
                  ctx.fillText(
                    Number(qty.toPrecision(3)).toString(),
                    px + (side === "buy" ? half : -half) / 2,
                    (top + bottom) / 2,
                    half - 2,
                  );
                }
              }
            }
          }
          continue;
        }
        const session = spec.code === "SVP";
        ctx.fillText(spec.code + (zh ? " · K 线成交量估算" : " · Estimated from bars"), width - 10, tagY);
        tagY += 16;
        const groups = session ? visibleSessionGroups(rows, visible, String(options.anchor)) : [visible];
        for (const group of groups) {
          const start = x(group[0]!),
            end = x(group.at(-1)!);
          if (start == null || end == null || end < 0 || start > width) continue;
          const profile = volumeProfile(group, count);
          if (!profile?.max) continue;
          const right = session ? end + spacing / 2 : width - 2;
          const span = session
            ? Math.min(170, Math.max(1, end - start + spacing) * 0.7)
            : Math.min(240, width * 0.32);
          ctx.fillStyle = palette[0]!;
          for (let j = 0; j < count; j++) {
            const value = profile.levels[j]!;
            if (!value) continue;
            const from = y(profile.low + j * profile.step),
              to = y(profile.low + (j + 1) * profile.step);
            if (from == null || to == null) continue;
            const barWidth = (span * value) / profile.max;
            ctx.globalAlpha = j === profile.poc ? 0.78 : 0.27;
            ctx.fillRect(right - barWidth, Math.min(from, to), barWidth, Math.max(1, Math.abs(from - to) - 1));
          }
          ctx.globalAlpha = 1;
        }
      }
    } finally {
      ctx.restore();
    }
  }
}
