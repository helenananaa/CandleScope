/** Never let a short tile turn a small but nonzero reading into a displayed zero. */
export function panelNumber(locale: string, kind: "events" | "heatmap") {
  const tile = kind === "heatmap";
  const options: Intl.NumberFormatOptions = {
    signDisplay: tile ? "exceptZero" : "auto",
    maximumSignificantDigits: tile ? 6 : 15,
  };
  const normal = new Intl.NumberFormat(locale, options);
  const exponent = new Intl.NumberFormat(locale, { ...options, notation: "scientific" });
  return (value: number) => {
    const magnitude = Math.abs(value);
    if (magnitude === 0) return normal.format(0);
    return magnitude < (tile ? 1e-4 : 1e-8) || magnitude >= (tile ? 1e6 : 1e15)
      ? exponent.format(value) : normal.format(value);
  };
}
