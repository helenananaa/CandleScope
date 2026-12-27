import assert from "node:assert/strict";
import test from "node:test";
import { contrastRatio, parseColor } from "../../chart-adapter/legibleColor.js";
import { DEFAULT_MARKET_COLORS, LIGHT_DEFAULT_MARKET_COLORS } from "../../chart-adapter/chartPalette.js";
import { marketRailQuoteColors } from "../marketRailQuoteColors.js";

test("both market presets keep the quote and its tint together when directions reverse", () => {
  for (const { up, down } of [DEFAULT_MARKET_COLORS, LIGHT_DEFAULT_MARKET_COLORS]) {
    const normal = marketRailQuoteColors(up, down);
    const reversed = marketRailQuoteColors(down.toUpperCase(), up.toUpperCase());
    for (const suffix of ["ink", "hover", "on-tint"] as const) {
      assert.match(normal[`--wl-up-${suffix}`], /--quote-green/);
      assert.match(normal[`--wl-down-${suffix}`], /--quote-red/);
      assert.equal(reversed[`--wl-up-${suffix}`], normal[`--wl-down-${suffix}`]);
      assert.equal(reversed[`--wl-down-${suffix}`], normal[`--wl-up-${suffix}`]);
    }
  }
});

test("custom rail quotes remain legible over hovered rows, badges and depth bars", () => {
  for (const color of ["#ffff00", "#000022", "#00ffff", "#ff80ff", "#000000", "#ffffff"]) {
    const palette = marketRailQuoteColors(color, "#ff80ff");
    for (const [index, surface] of ["#e6e7ea", "#272930"].entries()) {
      const ink = parseColor(palette["--wl-up-ink"].match(/#[\da-f]{6}/gi)![index]!)!;
      const onTint = parseColor(palette["--wl-up-on-tint"].match(/#[\da-f]{6}/gi)![index]!)!;
      const bg = parseColor(surface)!;
      assert.ok(contrastRatio(ink, bg) >= 4.5, `${color} on ${surface}`);
      for (const [base, alpha] of [[ink, 0.09], [parseColor(color)!, 0.11]] as const) {
        const tinted = bg.map((v, i) => Math.round(v * (1 - alpha) + base[i]! * alpha)) as typeof bg;
        assert.ok(contrastRatio(onTint, tinted) >= 4.5, `${color} on tinted ${surface}`);
      }
    }
  }
});
