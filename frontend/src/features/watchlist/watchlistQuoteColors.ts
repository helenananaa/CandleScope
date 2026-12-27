import { DEFAULT_MARKET_COLORS, LIGHT_DEFAULT_MARKET_COLORS } from "../../chart-adapter/chartPalette.js";
import { legibleOn } from "../../chart-adapter/legibleColor.js";

function quoteInk(color: string) {
  const hex = color.trim().toLowerCase();
  const hue = hex === DEFAULT_MARKET_COLORS.up || hex === LIGHT_DEFAULT_MARKET_COLORS.up ? "green"
    : hex === DEFAULT_MARKET_COLORS.down || hex === LIGHT_DEFAULT_MARKET_COLORS.down ? "red" : null;
  if (hue) return {
    text: `var(--quote-${hue})`,
    hover: `var(--quote-${hue}-hover)`,
    onTint: `var(--quote-${hue}-on-tint)`,
  };

  // Preserve custom hues. The hover row has the least contrast in either
  // theme; the extra margin accounts for the 9% tint under the percentage.
  const ink = (ratio: number) =>
    `light-dark(${legibleOn(color, "#e6e7ea", ratio)}, ${legibleOn(color, "#272930", ratio)})`;
  const text = ink(4.55);
  return { text, hover: text, onTint: ink(5.6) };
}

export function watchlistQuoteColors(
  upColor: string = DEFAULT_MARKET_COLORS.up,
  downColor: string = DEFAULT_MARKET_COLORS.down,
) {
  const up = quoteInk(upColor);
  const down = quoteInk(downColor);
  return {
    "--wl-up-ink": up.text,
    "--wl-down-ink": down.text,
    "--wl-up-hover": up.hover,
    "--wl-down-hover": down.hover,
    "--wl-up-on-tint": up.onTint,
    "--wl-down-on-tint": down.onTint,
  };
}
