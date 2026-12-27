import assert from "node:assert/strict";
import test from "node:test";
import { contrastRatio, parseColor } from "../../../chart-adapter/legibleColor.js";
import { DEFAULT_MARKET_COLORS, LIGHT_DEFAULT_MARKET_COLORS } from "../../../chart-adapter/chartPalette.js";
import { watchlistQuoteColors } from "../watchlistQuoteColors.js";

test("both market presets keep the quote and its tint together when directions reverse", () => {
  for (const { up, down } of [DEFAULT_MARKET_COLORS, LIGHT_DEFAULT_MARKET_COLORS]) {
    const normal = watchlistQuoteColors(up, down);
    const reversed = watchlistQuoteColors(down.toUpperCase(), up.toUpperCase());
    for (const suffix of ["ink", "hover", "on-tint"] as const) {
      assert.match(normal[`--wl-up-${suffix}`], /--quote-green/);
      assert.match(normal[`--wl-down-${suffix}`], /--quote-red/);
      assert.equal(reversed[`--wl-up-${suffix}`], normal[`--wl-down-${suffix}`]);
      assert.equal(reversed[`--wl-down-${suffix}`], normal[`--wl-up-${suffix}`]);
    }
  }
});

test("custom watchlist ink stays readable on hovered rows with and without a tint", () => {
  for (const color of ["#ffff00", "#000022", "#00ffff", "#ff80ff", "#000000", "#ffffff"]) {
    const palette = watchlistQuoteColors(color, "#ff80ff");
    for (const [index, surface] of ["#e6e7ea", "#272930"].entries()) {
      const ink = parseColor(palette["--wl-up-ink"].match(/#[\da-f]{6}/gi)![index]!)!;
      const onTint = parseColor(palette["--wl-up-on-tint"].match(/#[\da-f]{6}/gi)![index]!)!;
      const bg = parseColor(surface)!;
      const tinted = bg.map((v, i) => Math.round(v * 0.91 + ink[i]! * 0.09)) as typeof bg;
      assert.ok(contrastRatio(ink, bg) >= 4.5, `${color} on ${surface}`);
      assert.ok(contrastRatio(onTint, tinted) >= 4.5, `${color} on tinted ${surface}`);
    }
  }
});
