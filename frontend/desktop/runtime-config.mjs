export function resolvePineChartTransport(value = "calculation") {
  if (value !== "calculation" && value !== "snapshot") {
    throw new Error("CANDLESCOPE_PINE_CHART_TRANSPORT must be calculation or snapshot");
  }
  return value;
}
