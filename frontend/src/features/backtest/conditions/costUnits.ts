/** Costs in the strategy UI are percentages. The matching API uses basis
 * points, Python drafts keep decimal strings, and Pine commissions use %.
 * Move the decimal point as text, avoiding round-off and empty -> 0. */
function shift(value: number | string, places: number): string {
  const raw = String(value).trim();
  const match = /^([+-]?)(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(raw);
  if (!match || !(match[2] || match[3]) || !Number.isFinite(Number(raw))) return "";
  const exponent = Number(match[4] || 0);
  if (Math.abs(exponent) > 350) return "";
  const digits = match[2]! + (match[3] ?? "");
  const cut = match[2]!.length + exponent + places;
  const integer = (cut <= 0 ? "0" : digits.padEnd(cut, "0").slice(0, cut)).replace(/^0+(?=\d)/, "");
  const fraction = ("0".repeat(Math.max(0, -cut)) + digits.slice(Math.max(0, cut))).replace(/0+$/, "");
  return (match[1] === "-" ? "-" : "") + integer + (fraction ? "." + fraction : "");
}

export const decimalText = (value: number | string) => shift(value, 0);
export const bpsToPercent = (bps: number | string) => shift(bps, -2);
export const percentToBps = (percent: number | string) => shift(percent, 2);
