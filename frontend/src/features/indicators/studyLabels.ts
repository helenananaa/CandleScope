// Short catalog descriptions also document the assumptions behind each chart study.
const details: Record<string, readonly [string, string]> = {
  SUPERTREND: ["按 ATR 跟踪趋势，转向时切换颜色", "ATR trailing levels by trend direction"],
  VWAP: ["按 UTC 重置，使用已加载的典型价与成交量", "UTC anchors using loaded HLC3 and volume"],
  KDJ: ["K、D 平滑随机值，J 反映两线偏离", "Smoothed K and D with J = 3K − 2D"],
  STOCHRSI: ["衡量 RSI 在近期区间的位置", "Position of RSI within its recent range"],
  DMI: ["用 +DI、−DI 看方向，ADX 看趋势强度", "Directional indicators and ADX trend strength"],
  OBV: ["按涨跌累加成交量，从已加载首根起算", "Signed volume from the first loaded bar"],
  DONCHIAN: ["周期内最高价、最低价及中线", "Rolling high, low and midpoint"],
  CCI: ["典型价相对均值的偏离程度", "Typical price relative to its moving average"],
  SAR: ["点状显示跟踪价与反转位置", "Trailing stop and reversal points"],
  MA_RIBBON: ["一次添加 6 条均线，周期与颜色可独立设置", "Six averages with independent lengths and colors"],
  WMA: ["近期价格的权重更高", "Linearly weighted closing prices"],
  HMA: ["组合不同周期的加权均线", "Hull smoothing of weighted moving averages"],
  VWMA: ["按成交量加权的滚动收盘均价", "Rolling closes weighted by volume"],
  ICHIMOKU: [
    "云带与迟行线按设定周期移动，仅绘制到图表末端",
    "Displaced spans and lagging closes within the chart",
  ],
  STOCH: ["收盘价在近期高低区间的位置", "Position of the close in its high-low range"],
  WILLR: ["以 −100 到 0 表示收盘价的相对位置", "Range position of the close from −100 to 0"],
  ROC: ["与指定周期前相比的涨跌幅（%）", "Percentage change over the selected length"],
  MOM: ["当前收盘价减去指定周期前的收盘价", "Change in closing price over the selected length"],
  KC: ["以 EMA 为中心，按 ATR 设置通道宽度", "An EMA with ATR-based upper and lower bands"],
  BBW: ["布林带宽度占中轨的百分比", "Bollinger band width as a percentage of the basis"],
  BBP: ["下轨为 0，上轨为 1，可超出区间", "Position relative to the bands at 0 and 1"],
  HV: ["用对数收益率计算年化波动率（%）", "Annualized log-return volatility (%)"],
  MFI: ["结合典型价与成交量计算资金流量", "Momentum from typical price and volume"],
  CMF: ["按收盘位置衡量量价压力", "Volume-weighted closing pressure"],
  RVOL: ["当前成交量与此前平均成交量之比", "Current volume divided by the prior average"],
  ADL: ["从已加载首根起累加资金流量", "Cumulative money flow from loaded bars"],
  PIVOTS: ["使用上一完整 UTC 周期的高低收计算", "Levels from the prior complete UTC period"],
  ZIGZAG: ["按收盘价反转幅度确认后回连拐点", "Connect pivots retrospectively after a confirmed reversal"],
  FRACTALS: ["右侧 K 线收盘后，在确认处标记分形", "Mark fractals only after right-side bars close"],
  VRVP: ["按可见 K 线量价估算，最深色为最大量价位", "Visible bars, estimated by price overlap. Darker peak bin"],
  SVP: ["按 UTC 分期，根据已加载 K 线估算成交分布", "UTC sessions estimated from loaded bar volumes"],
  SQUEEZE: ["柱形显示动量，零轴圆点表示波动挤压", "Momentum bars with squeeze dots at zero"],
  OI_DELTA: ["按合约采样显示未平仓量净变化", "Net change between derivative open interest samples"],
  LSR: ["Binance U 本位合约的多空账户数量比", "Binance USD-M long/short account ratio"],
  FOOTPRINT: ["仅使用已收到的逐笔成交，放大查看卖量与买量", "Observed trades only. Zoom to read sells and buys"],
  FUNDING_HEAT: ["合约已结算费率，颜色深浅表示绝对值", "Settled funding rates shaded by absolute size"],
  DIVERGENCE: [
    "比较相邻拐点，在右侧 K 线收盘确认时标记",
    "Compare consecutive pivots and mark the confirmation bar",
  ],
};

export function studyDescription(code: string, zh: boolean) {
  return details[code]?.[zh ? 0 : 1] ?? code;
}
const plotLabels: Record<string, string> = {
  Up: "上涨趋势",
  Down: "下跌趋势",
  Upper: "上轨",
  Lower: "下轨",
  Middle: "中轨",
  High: "高点",
  Low: "低点",
  Tenkan: "转换线",
  Kijun: "基准线",
  "Span A": "先行线 A",
  "Span B": "先行线 B",
  Chikou: "迟行线",
  Profile: "分布",
  Momentum: "动量",
  Squeeze: "挤压点",
  Buy: "主动买入",
  Sell: "主动卖出",
  Bull: "底背离",
  Bear: "顶背离",
  Positive: "正费率",
  Negative: "负费率",
  "Long / Short": "多空比",
};

export function studyColorLabel(plot: string, zh: boolean) {
  return zh ? (plotLabels[plot] ?? plot) + " 颜色" : plot + " color";
}
export function studyInputLabel(code: string, key: string, label: string, zh: boolean) {
  if (key === "mult") {
    if (code === "KC" || code === "SUPERTREND") return zh ? "ATR 倍数" : "ATR multiplier";
    if (code === "SQUEEZE") return zh ? "布林带倍数" : "Bollinger multiplier";
    return zh ? "标准差倍数" : "Deviation multiplier";
  }
  if (code === "DIVERGENCE" && key === "period") return zh ? "RSI 周期" : "RSI length";
  if (zh) return label;
  const english: Record<string, string> = {
    period: "Length",
    anchor: "Reset (UTC)",
    bins: "Price rows",
    rsiPeriod: "RSI length",
    smoothK: "Smooth K",
    smoothD: "Smooth D",
    adxPeriod: "ADX smoothing",
    days: "Days per year",
    atrPeriod: "ATR length",
    kcMult: "KC multiplier",
    start: "Initial factor",
    conversion: "Conversion length",
    basePeriod: "Base length",
    span: "Span B length",
    deviation: "Reversal (%)",
    saturation: "Full intensity (%)",
    left: "Left bars",
    right: "Right bars",
    bands: "Show deviation bands",
  };
  return (
    english[key] ??
    (key.startsWith("length")
      ? "MA " + String(Number(key.slice(6)) + 1) + " length"
      : key.charAt(0).toUpperCase() + key.slice(1))
  );
}
export function studyOptionLabel(text: string, zh: boolean) {
  const labels: Record<string, string> = { day: "每日", week: "每周", month: "每月" };
  return zh ? (labels[text] ?? text) : text;
}
