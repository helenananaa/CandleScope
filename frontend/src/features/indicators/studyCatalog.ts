import type { IndicatorDefinition, IndicatorParameterSchema, IndicatorPreset } from "./indicatorTypes.js";
import { studyColorLabel, studyDescription, studyInputLabel } from "./studyLabels.js";

type Input = IndicatorParameterSchema & { key: string; label: string };
const int = (key: string, label: string, value: number, min = 1, max = 500): Input => ({
  key,
  label,
  default: value,
  min,
  max,
  type: "int",
  step: 1,
});
const period = (value: number, min = 2) => int("period", "计算周期", value, min);
const decimal = (key: string, label: string, value: number, step = 0.1, max = 100): Input => ({
  key,
  label,
  default: value,
  min: step,
  max,
  type: "float",
  step,
});
const choice = (key: string, label: string, ...options: string[]): Input => ({
  key,
  label,
  type: "string",
  options,
  default: options[0],
});
const reset = choice("anchor", "重置周期（UTC）", "day", "week", "month");
const stoch = [int("smoothK", "K 平滑", 3), int("smoothD", "D 平滑", 3)];
const mult = (value: number) => decimal("mult", "倍数", value);
const swing = [int("left", "左侧确认根数", 2, 1, 50), int("right", "右侧确认根数", 2, 1, 50)];
const bins = int("bins", "价格档数", 24, 6, 80);
const palette = ["#497df4", "#f59e0b", "#14b8a6", "#a855f7", "#ef4444", "#64748b"];
export interface StudySpec {
  code: string;
  zh: string;
  en: string;
  category: string;
  pane: "main" | "sub";
  inputs: Input[];
  outputs: string[];
  colors: string[];
  display: "line" | "histogram" | "dots" | "overlay" | "heat";
}
function spec(
  code: string,
  zh: string,
  en: string,
  category: string,
  pane: "main" | "sub",
  inputs: Input[],
  outputs = [code],
  display: StudySpec["display"] = "line",
  colors = palette,
): StudySpec {
  return { code, zh, en, category, pane, inputs, outputs, display, colors };
}

// Output names are stable across locales, template restores and chart instances.
export const STUDIES = [
  spec("SUPERTREND", "超级趋势", "Supertrend", "trend", "main", [period(10), mult(3)], ["Up", "Down"], "line", [
    "#16a34a",
    "#dc2626",
  ]),
  spec(
    "VWAP",
    "周期成交量加权均价",
    "Session VWAP",
    "volume",
    "main",
    [reset, mult(1), { key: "bands", label: "显示标准差带", type: "bool", default: true }],
    ["VWAP", "Upper", "Lower"],
  ),
  spec("KDJ", "随机指标", "KDJ", "oscillator", "sub", [period(9), ...stoch], ["K", "D", "J"]),
  spec(
    "STOCHRSI",
    "随机相对强弱指标",
    "Stochastic RSI",
    "oscillator",
    "sub",
    [int("rsiPeriod", "RSI 周期", 14, 2), period(14), ...stoch],
    ["%K", "%D"],
  ),
  spec(
    "DMI",
    "动向指标与趋势强度",
    "Directional movement / ADX",
    "trend",
    "sub",
    [period(14), int("adxPeriod", "ADX 平滑", 14)],
    ["+DI", "−DI", "ADX"],
    "line",
    ["#16a34a", "#dc2626", "#497df4"],
  ),
  spec("OBV", "能量潮", "On-balance volume", "volume", "sub", []),
  spec("DONCHIAN", "唐奇安通道", "Donchian channels", "trend", "main", [period(20)], ["Upper", "Middle", "Lower"]),
  spec("CCI", "商品通道指数", "Commodity channel index", "oscillator", "sub", [period(20)]),
  spec(
    "SAR",
    "抛物线转向",
    "Parabolic SAR",
    "trend",
    "main",
    [
      decimal("start", "初始加速因子", 0.02, 0.01, 1),
      decimal("increment", "加速步长", 0.02, 0.01, 1),
      decimal("maximum", "最大加速因子", 0.2, 0.01, 1),
    ],
    ["SAR"],
    "dots",
  ),
  spec(
    "MA_RIBBON",
    "均线组合",
    "Moving average ribbon",
    "trend",
    "main",
    [
      choice("method", "均线类型", "SMA", "EMA", "WMA"),
      ...[5, 10, 20, 60, 120, 200].map((n, i) => int("length" + i, "均线 " + (i + 1) + " 周期", n)),
    ],
    ["MA 1", "MA 2", "MA 3", "MA 4", "MA 5", "MA 6"],
  ),
  spec("WMA", "加权移动平均线", "Weighted moving average", "trend", "main", [period(20)]),
  spec("HMA", "赫尔移动平均线", "Hull moving average", "trend", "main", [period(20)]),
  spec("VWMA", "成交量加权移动平均线", "Volume-weighted moving average", "volume", "main", [period(20)]),
  spec(
    "ICHIMOKU",
    "一目均衡表",
    "Ichimoku cloud",
    "trend",
    "main",
    [
      int("conversion", "转换线周期", 9),
      int("basePeriod", "基准线周期", 26),
      int("span", "先行线 B 周期", 52),
      int("displacement", "前移根数", 26, 0),
    ],
    ["Tenkan", "Kijun", "Span A", "Span B", "Chikou"],
  ),
  spec("STOCH", "随机震荡指标", "Stochastic", "oscillator", "sub", [period(14), ...stoch], ["%K", "%D"]),
  spec("WILLR", "威廉指标", "Williams %R", "oscillator", "sub", [period(14)], ["%R"]),
  spec("ROC", "变化率", "Rate of change", "momentum", "sub", [period(12, 1)]),
  spec("MOM", "动量", "Momentum", "momentum", "sub", [period(10, 1)]),
  spec(
    "KC",
    "肯特纳通道",
    "Keltner channels",
    "volatility",
    "main",
    [period(20), int("atrPeriod", "ATR 周期", 10), mult(2)],
    ["EMA", "Upper", "Lower"],
  ),
  spec("BBW", "布林带宽度", "Bollinger bandwidth", "volatility", "sub", [period(20), mult(2)]),
  spec("BBP", "布林带百分比", "Bollinger %B", "volatility", "sub", [period(20), mult(2)], ["%B"]),
  spec(
    "HV",
    "历史波动率（年化）",
    "Annualized historical volatility",
    "volatility",
    "sub",
    [period(20), int("days", "年化天数", 365, 1, 366)],
    ["HV %"],
  ),
  spec("MFI", "资金流量指数", "Money flow index", "volume", "sub", [period(14)]),
  spec("CMF", "蔡金资金流量", "Chaikin money flow", "volume", "sub", [period(20)]),
  spec("RVOL", "相对成交量", "Relative volume", "volume", "sub", [period(20)], ["RVOL"], "histogram"),
  spec("ADL", "累积派发线", "Accumulation / distribution", "volume", "sub", [], ["A/D"]),
  spec(
    "PIVOTS",
    "经典枢轴点",
    "Classic pivot points",
    "levels",
    "main",
    [reset],
    ["P", "R1", "S1", "R2", "S2", "R3", "S3"],
    "line",
    ["#497df4", "#ef4444", "#22c55e", "#f97316", "#14b8a6", "#e11d48", "#0891b2"],
  ),
  spec(
    "ZIGZAG",
    "之字转向",
    "ZigZag",
    "levels",
    "main",
    [decimal("deviation", "反转幅度 (%)", 5, 0.1)],
    ["ZigZag"],
  ),
  spec("FRACTALS", "分形", "Confirmed fractals", "levels", "main", swing, ["High", "Low"], "dots", [
    "#ef4444",
    "#16a34a",
  ]),
  spec(
    "VRVP",
    "可见范围成交量分布",
    "Visible range volume profile",
    "volume",
    "main",
    [bins],
    ["Profile"],
    "overlay",
  ),
  spec(
    "SVP",
    "分期成交量分布",
    "Session volume profile",
    "volume",
    "main",
    [choice("anchor", "分期（UTC）", "day", "week"), bins],
    ["Profile"],
    "overlay",
  ),
  spec(
    "SQUEEZE",
    "挤压动量",
    "Squeeze momentum",
    "momentum",
    "sub",
    [period(20), mult(2), decimal("kcMult", "KC 倍数", 1.5)],
    ["Momentum", "Squeeze"],
    "histogram",
  ),
  spec("OI_DELTA", "未平仓量变化", "Open interest delta", "contract-data", "sub", [], ["Δ OI"], "histogram"),
  spec("LSR", "多空账户比", "Long / short account ratio", "contract-data", "sub", [], ["Long / Short"]),
  spec(
    "FOOTPRINT",
    "买卖足迹图",
    "Volume footprint",
    "order-flow",
    "main",
    [int("bins", "每根价格档数", 8, 2, 24)],
    ["Buy", "Sell"],
    "overlay",
    ["#16a34a", "#dc2626"],
  ),
  spec(
    "FUNDING_HEAT",
    "资金费率热力图",
    "Funding rate heatmap",
    "contract-data",
    "sub",
    [decimal("saturation", "满色费率 (%)", 0.02, 0.001)],
    ["Funding %"],
    "heat",
    ["#16a34a", "#dc2626"],
  ),
  spec(
    "DIVERGENCE",
    "自动背离",
    "Confirmed divergence",
    "momentum",
    "main",
    [choice("oscillator", "背离依据", "RSI", "MACD", "CVD"), period(14), ...swing],
    ["Bull", "Bear"],
    "dots",
    ["#16a34a", "#dc2626"],
  ),
];
const byCode = new Map(STUDIES.map((item) => [item.code, item]));
export function studySpec(indicator: Pick<IndicatorDefinition, "engineName" | "kind" | "is_builtin">) {
  if (indicator.kind === "script" || indicator.kind === "custom" || indicator.is_builtin === false)
    return undefined;
  return byCode.get(indicator.engineName ?? "");
}
export function colorKey(index: number) {
  return "plotColor" + index;
}
export function colorSlots(study: StudySpec) {
  return study.display === "heat" ? ["Positive", "Negative"] : study.outputs;
}
export function studyPalette(spec: StudySpec, params: Record<string, unknown> = {}) {
  return colorSlots(spec).map((_, i) => {
    const value = params[colorKey(i)];
    return typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value)
      ? value
      : spec.colors[i % spec.colors.length]!;
  });
}
export function studyOptions(spec: StudySpec, params: Record<string, unknown> = {}) {
  const result: Record<string, number | string | boolean> = {};
  for (const input of spec.inputs) {
    const value = params[input.key] ?? input.default;
    if (input.type === "bool") result[input.key] = value === true;
    else if (input.options)
      result[input.key] = input.options.includes(String(value)) ? String(value) : String(input.default);
    else {
      const n = Number(value);
      result[input.key] = Number.isFinite(n)
        ? Math.min(input.max!, Math.max(input.min!, input.type === "int" ? Math.floor(n) : n))
        : Number(input.default);
    }
  }
  return result;
}
export function studyPresets(zh: boolean): IndicatorPreset[] {
  return STUDIES.map((s) => {
    const paramSchema = [
      ...s.inputs.map((p) => ({ ...p, label: studyInputLabel(s.code, p.key, p.label, zh) })),
      ...colorSlots(s).map((output, i) => ({
        key: colorKey(i),
        type: "color",
        label: studyColorLabel(output, zh),
        default: s.colors[i % s.colors.length],
      })),
    ];
    return {
      id: "study-" + s.code.toLowerCase(),
      engineName: s.code,
      name: zh ? s.zh : s.en,
      description: studyDescription(s.code, zh),
      params: Object.fromEntries(paramSchema.map((p) => [p.key, p.default])),
      paramSchema,
      category: s.category,
      paneTarget: s.pane,
      kind: "builtin",
      script: "",
      outputs: s.outputs,
      is_builtin: true,
      isPreset: true,
      defaultEnabled: false,
    };
  });
}
