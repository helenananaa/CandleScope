import assert from "node:assert/strict";
import test from "node:test";

import { detectSystemLocale, systemLanguages } from "../../../i18n/index.js";
import {
  coverDesktopCaption,
  normalizeSettings,
  parseStoredSettings,
  settingsFromStorageChange,
} from "../chartAppearanceSettings.js";

test("overlapping modals restore the current Windows caption only when the last one closes", () => {
  const reports: unknown[] = [];
  const bridge = { integratedTitleBar: false, setAppearance: (value: unknown) => reports.push(value) };
  const colors: Record<string, string> = {
    "--surface-0": "#ffffff", "--surface-1": "#f7f7f8", "--text-primary": "#17181b",
  };
  const globals = {
    window: { candlescopeDesktop: bridge }, document: { documentElement: {} },
    getComputedStyle: () => ({ getPropertyValue: (key: string) => colors[key] }),
  };
  const previous = Object.keys(globals).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const);
  try {
    Object.assign(globalThis, globals);
    assert.equal(coverDesktopCaption(), undefined);
    bridge.integratedTitleBar = true;
    const date = coverDesktopCaption();
    const settings = coverDesktopCaption();
    date?.();
    assert.deepEqual(reports, [{ background: "#ffffff", titleBar: { color: "#f7f7f8", symbolColor: "#17181b", blurred: true } }]);
    colors["--surface-1"] = "#141518";
    colors["--text-primary"] = "#e9eaec";
    settings?.();
    assert.equal(reports.length, 2);
    assert.deepEqual(reports[1], { background: "#ffffff", titleBar: { color: "#141518", symbolColor: "#e9eaec" } });
  } finally {
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  }
});

test("settings normalization backfills cache budget defaults for old saved settings", () => {
  const settings = normalizeSettings({
    theme: "light",
    cacheLimits: { minutes: 100, hours: 20, daily: 0 },
  });

  assert.equal(settings.theme, "light");
  assert.equal(settings.chartType, "candlestick");
  assert.equal(settings.renkoBoxSizeMode, "atr");
  assert.equal(settings.renkoAtrLength, 14);
  assert.equal(settings.renkoBoxSize, 1);
  assert.equal(settings.pointFigureBoxSizeMode, "atr");
  assert.equal(settings.pointFigureAtrLength, 14);
  assert.equal(settings.pointFigureBoxSize, 1);
  assert.equal(settings.pointFigureReversalAmount, 3);
  assert.equal(settings.kagiReversalMode, "atr");
  assert.equal(settings.kagiAtrLength, 14);
  assert.equal(settings.kagiReversalAmount, 1);
  assert.equal(settings.lineBreakNumberOfLines, 3);
  assert.equal(settings.frontendCacheBudgetBytes, 64 * 1024 * 1024);
  assert.equal(settings.sqliteStorageBudgetBytes, null);
  assert.equal(settings.storageRowLimitsEnabled, false);
  assert.equal(settings.locale, "zh-CN");
});

test("settings normalization defaults locale to zh-CN and accepts English aliases", () => {
  assert.equal(normalizeSettings({}).locale, "zh-CN");
  assert.equal(normalizeSettings({ locale: "en" }).locale, "en");
  assert.equal(normalizeSettings({ locale: "en-US" }).locale, "en");
  assert.equal(normalizeSettings({ locale: "zh-Hans" }).locale, "zh-CN");
  assert.equal(normalizeSettings({ locale: "es" }).locale, "es");
  assert.equal(normalizeSettings({ locale: "es-ES" }).locale, "es");
  assert.equal(normalizeSettings({ locale: "es-MX" }).locale, "es");
  assert.equal(normalizeSettings({ locale: "fr-FR" }).locale, "fr");
  assert.equal(normalizeSettings({ locale: "fr-CA" }).locale, "fr");
  assert.equal(normalizeSettings({ locale: "ja" }).locale, "ja");
  assert.equal(normalizeSettings({ locale: "ja-JP" }).locale, "ja");
  assert.equal(normalizeSettings({ locale: "ko" }).locale, "ko");
  assert.equal(normalizeSettings({ locale: "ko-KR" }).locale, "ko");
  assert.equal(normalizeSettings({ locale: "KO-kr" }).locale, "ko");
  assert.equal(normalizeSettings({ locale: "pt-BR" }).locale, "pt-BR");
  assert.equal(normalizeSettings({ locale: "pt-br" }).locale, "pt-BR");
  assert.equal(normalizeSettings({ locale: "PT-BR" }).locale, "pt-BR");
  assert.equal(normalizeSettings({ locale: "pt" }).locale, "zh-CN");
  assert.equal(normalizeSettings({ locale: "pt-PT" }).locale, "pt-PT");
  assert.equal(normalizeSettings({ locale: "th" }).locale, "th");
  assert.equal(normalizeSettings({ locale: "nl-NL" }).locale, "nl");
  assert.equal(normalizeSettings({ locale: "ar" }).locale, "ar");
  assert.equal(normalizeSettings({ locale: "zh-Hant" }).locale, "zh-Hant");
  assert.equal(normalizeSettings({ locale: "ru" }).locale, "ru");
  assert.equal(normalizeSettings({ locale: "ru-RU" }).locale, "ru");
});

test("settings persist and restore zh-TW across storage events and old settings", () => {
  assert.equal(normalizeSettings({ locale: "zh-TW" }).locale, "zh-TW");
  assert.equal(normalizeSettings({ locale: "zh-tw" }).locale, "zh-TW");
  assert.equal(normalizeSettings({ locale: "zh-Hant-TW" }).locale, "zh-TW");
  assert.equal(parseStoredSettings(JSON.stringify({ locale: "zh-TW" })).locale, "zh-TW");
  const incoming = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    locale: "zh-Hant-TW",
  }));
  assert.equal(incoming?.locale, "zh-TW");
  assert.equal(normalizeSettings({ theme: "light" }).locale, "zh-CN");
  assert.equal(normalizeSettings({ locale: "zh-HK" }).locale, "zh-HK");
  assert.equal(normalizeSettings({ locale: "zh-MO" }).locale, "zh-MO");
  assert.equal(normalizeSettings({ locale: "zh-Hant" }).locale, "zh-Hant");
  assert.equal(normalizeSettings({ locale: "zh-Hant-TW" }).locale, "zh-TW");
});

test("settings storage changes synchronize the complete settings snapshot across windows", () => {
  const incoming = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    theme: "light",
    locale: "en-US",
  }));
  assert.equal(incoming?.theme, "light");
  assert.equal(incoming?.locale, "en");
  const korean = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    locale: "ko-KR",
  }));
  assert.equal(korean?.locale, "ko");
  const russian = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    theme: "dark",
    locale: "ru-RU",
  }));
  assert.equal(russian?.locale, "ru");
  assert.equal(parseStoredSettings(JSON.stringify({ locale: "ru" })).locale, "ru");
  assert.equal(settingsFromStorageChange("unrelated-key", "{}"), null);
  // Clearing storage in another window is a fresh profile: it follows the system like a first launch.
  assert.equal(settingsFromStorageChange(null, null)?.locale, detectSystemLocale() ?? (systemLanguages().length > 0 ? "en" : "zh-CN"));
  const spanish = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    locale: "es-MX",
  }));
  assert.equal(spanish?.locale, "es");
  const persisted = parseStoredSettings(JSON.stringify({ locale: "es-ES" }));
  assert.equal(persisted.locale, "es");
  const french = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    locale: "fr-CA",
  }));
  assert.equal(french?.locale, "fr");
  assert.equal(settingsFromStorageChange("candlescope-settings", JSON.stringify({
    locale: "ja-JP",
  }))?.locale, "ja");

  const ptIncoming = settingsFromStorageChange("candlescope-settings", JSON.stringify({
    theme: "dark",
    locale: "pt-br",
  }));
  assert.equal(ptIncoming?.locale, "pt-BR");
  assert.equal(
    settingsFromStorageChange("candlescope-settings", JSON.stringify({ locale: "pt-PT" }))?.locale,
    "pt-PT",
  );
  assert.equal(
    settingsFromStorageChange("candlescope-settings", JSON.stringify({ locale: "th-TH" }))?.locale,
    "th",
  );
});

test("settings normalization preserves supported chart types and rejects stale values", () => {
  assert.equal(normalizeSettings({ chartType: "area" }).chartType, "area");
  assert.equal(normalizeSettings({ chartType: "heikin-ashi" }).chartType, "heikin-ashi");
  assert.equal(normalizeSettings({ chartType: "line-with-markers" }).chartType, "line-with-markers");
  assert.equal(normalizeSettings({ chartType: "renko" }).chartType, "renko");
  assert.equal(normalizeSettings({ chartType: "point-and-figure" }).chartType, "point-and-figure");
  assert.equal(normalizeSettings({ chartType: "kagi" }).chartType, "kagi");
  assert.equal(normalizeSettings({ chartType: "line-break" }).chartType, "line-break");
});

test("settings normalization validates Renko runtime options", () => {
  assert.deepEqual(
    {
      mode: normalizeSettings({ renkoBoxSizeMode: "traditional" }).renkoBoxSizeMode,
      atr: normalizeSettings({ renkoAtrLength: 21 }).renkoAtrLength,
      box: normalizeSettings({ renkoBoxSize: 25.5 }).renkoBoxSize,
    },
    { mode: "traditional", atr: 21, box: 25.5 },
  );
  const fallback = normalizeSettings({
    renkoBoxSizeMode: "unknown",
    renkoAtrLength: 1,
    renkoBoxSize: 0,
  });
  assert.equal(fallback.renkoBoxSizeMode, "atr");
  assert.equal(fallback.renkoAtrLength, 14);
  assert.equal(fallback.renkoBoxSize, 1);
});

test("settings normalization validates Point & Figure runtime options", () => {
  assert.deepEqual(
    {
      mode: normalizeSettings({ pointFigureBoxSizeMode: "traditional" }).pointFigureBoxSizeMode,
      atr: normalizeSettings({ pointFigureAtrLength: 21 }).pointFigureAtrLength,
      box: normalizeSettings({ pointFigureBoxSize: 25.5 }).pointFigureBoxSize,
      reversal: normalizeSettings({ pointFigureReversalAmount: 5 }).pointFigureReversalAmount,
    },
    { mode: "traditional", atr: 21, box: 25.5, reversal: 5 },
  );
  const fallback = normalizeSettings({
    pointFigureBoxSizeMode: "unknown",
    pointFigureAtrLength: 1,
    pointFigureBoxSize: 0,
    pointFigureReversalAmount: 0,
  });
  assert.equal(fallback.pointFigureBoxSizeMode, "atr");
  assert.equal(fallback.pointFigureAtrLength, 14);
  assert.equal(fallback.pointFigureBoxSize, 1);
  assert.equal(fallback.pointFigureReversalAmount, 3);
});

test("settings normalization validates Kagi runtime options", () => {
  assert.deepEqual(
    {
      mode: normalizeSettings({ kagiReversalMode: "traditional" }).kagiReversalMode,
      atr: normalizeSettings({ kagiAtrLength: 21 }).kagiAtrLength,
      reversal: normalizeSettings({ kagiReversalAmount: 25.5 }).kagiReversalAmount,
    },
    { mode: "traditional", atr: 21, reversal: 25.5 },
  );
  const fallback = normalizeSettings({
    kagiReversalMode: "unknown",
    kagiAtrLength: 1,
    kagiReversalAmount: 0,
  });
  assert.equal(fallback.kagiReversalMode, "atr");
  assert.equal(fallback.kagiAtrLength, 14);
  assert.equal(fallback.kagiReversalAmount, 1);
});

test("settings normalization validates Line Break runtime options", () => {
  assert.equal(normalizeSettings({ lineBreakNumberOfLines: 5 }).lineBreakNumberOfLines, 5);
  assert.equal(normalizeSettings({ lineBreakNumberOfLines: 4.9 }).lineBreakNumberOfLines, 4);
  for (const value of [0, -1, 51, "invalid"]) {
    assert.equal(normalizeSettings({ lineBreakNumberOfLines: value }).lineBreakNumberOfLines, 3);
  }
});

test("settings storage and GC limits fail closed on malformed values", () => {
  assert.deepEqual(parseStoredSettings("{broken").cacheLimits, {
    seconds: 86400,
    minutes: 200000,
    hours: 50000,
    daily: 0,
  });

  const settings = normalizeSettings({
    cacheLimits: { minutes: -1, hours: "bad", daily: 100 },
    ephemeralCacheBars: -1,
    frontendCacheBudgetBytes: 1,
    sqliteStorageBudgetBytes: -5,
    storageRowLimitsEnabled: "yes",
  });
  assert.equal(settings.cacheLimits.minutes, 200000);
  assert.equal(settings.cacheLimits.hours, 50000);
  assert.equal(settings.cacheLimits.daily, 100);
  assert.equal(settings.ephemeralCacheBars, 86400);
  assert.equal(settings.frontendCacheBudgetBytes, 64 * 1024 * 1024);
  assert.equal(settings.sqliteStorageBudgetBytes, null);
  assert.equal(settings.storageRowLimitsEnabled, false);

  const coercionTraps = normalizeSettings({
    cacheLimits: { minutes: null, hours: false, daily: true },
    ephemeralCacheBars: true,
    frontendCacheBudgetBytes: "",
    sqliteStorageBudgetBytes: true,
  });
  assert.deepEqual(coercionTraps.cacheLimits, {
    seconds: 86400,
    minutes: 200000,
    hours: 50000,
    daily: 0,
  });
  assert.equal(coercionTraps.ephemeralCacheBars, 86400);
  assert.equal(coercionTraps.frontendCacheBudgetBytes, 64 * 1024 * 1024);
  assert.equal(coercionTraps.sqliteStorageBudgetBytes, null);
});


test("stored settings gain a seconds tier without changing unlimited retention", () => {
  const older = normalizeSettings({ cacheLimits: { minutes: 100, hours: 20, daily: 0 } });
  assert.equal(older.cacheLimits.seconds, 86400);
  assert.equal(older.cacheLimits.minutes, 100);
  assert.equal(normalizeSettings({ cachePreset: "unlimited" }).cacheLimits.seconds, 0);
  assert.equal(normalizeSettings({ cacheLimits: { seconds: 3600 } }).cacheLimits.seconds, 3600);
  assert.equal(normalizeSettings({ cacheLimits: { seconds: -1 } }).cacheLimits.seconds, 86400);
});

test("a stored custom app theme becomes dark or light by its background", () => {
  assert.equal(parseStoredSettings(JSON.stringify({ theme: "custom", customBg: "#f4efe2" })).theme, "light");
  const dark = parseStoredSettings(JSON.stringify({ theme: "custom", customBg: "#102030" }));
  assert.equal(dark.theme, "dark");
  assert.equal(dark.customBg, "#102030", "the colour stays as the starting value for a chart's own background");
  assert.equal(settingsFromStorageChange("candlescope-settings", JSON.stringify({ theme: "custom", customBg: "#ffffff" }))?.theme, "light");
  assert.equal(normalizeSettings({ theme: "custom" }).theme, "custom", "per-chart settings may still be custom");
});

test("first launch follows the first supported system language", () => {
  assert.equal(parseStoredSettings(null, ["ja-JP", "en-US"]).locale, "ja");
  assert.equal(parseStoredSettings(undefined, ["sw-KE", "de-AT", "en"]).locale, "de");
  assert.equal(parseStoredSettings("", ["zh-Hant-TW"]).locale, "zh-TW");
  assert.equal(parseStoredSettings(null, ["zh-HK"]).locale, "zh-HK");
  assert.equal(parseStoredSettings(null, ["pt-BR"]).locale, "pt-BR");
  assert.equal(parseStoredSettings(null, ["ar-EG"]).locale, "ar");
});

test("first launch falls back to English when no system language is supported", () => {
  assert.equal(parseStoredSettings(null, ["sw-KE", "pt", "not a tag"]).locale, "en");
  assert.equal(parseStoredSettings("{broken", ["sw"]).locale, "en");
});

test("first launch keeps zh-CN when the system names no language", () => {
  assert.equal(parseStoredSettings(null, []).locale, "zh-CN");
});

test("an unreadable save is treated as first launch", () => {
  assert.equal(parseStoredSettings("{broken", ["fr-CA"]).locale, "fr");
});

test("saved settings keep their language whatever the system prefers", () => {
  assert.equal(parseStoredSettings(JSON.stringify({ locale: "ko" }), ["en-US"]).locale, "ko");
  assert.equal(parseStoredSettings(JSON.stringify({ theme: "light" }), ["en-US"]).locale, "zh-CN");
});
