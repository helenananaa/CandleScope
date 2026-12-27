import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const SRC = fileURLToPath(new URL("../src/", import.meta.url));
const TOKENS = join(SRC, "styles", "tokens.css");

// Ratchet: raw color literals outside tokens.css may only go down.
// When a migration lowers the count, lower these numbers in the same change.
const MAX_RAW_HEX = 15;
const MAX_RAW_RGB = 49;

function styleSources(dir = SRC) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === "__tests__" ? [] : styleSources(path);
    return /\.css$|Styles\.tsx$/.test(entry.name) && path !== TOKENS ? [path] : [];
  });
}

function blockDeclarations(css, selectorName) {
  const match = css.match(new RegExp(`${selectorName.replace(/[[\]']/g, "\\$&")}\\s*\\{([^}]*)\\}`));
  assert.ok(match, `tokens.css must define ${selectorName}`);
  return Object.fromEntries(
    [...match[1].matchAll(/(--[a-z0-9-]+):\s*(#[0-9a-f]{6})\b/gi)].map(([, name, value]) => [name, value]),
  );
}

function luminance(hex) {
  const channels = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
}

function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const TEXT_TOKENS = ["--text-primary", "--text-secondary", "--text-muted", "--text-accent", "--text-success", "--text-danger", "--text-warning", "--text-info", "--text-purple"];
const SURFACES = ["--surface-0", "--surface-1", "--surface-2"];

test("every text token reaches WCAG AA on every surface in both themes", () => {
  const css = readFileSync(TOKENS, "utf8");
  const dark = blockDeclarations(css, ":root");
  const light = { ...dark, ...blockDeclarations(css, "[data-theme='light']") };
  const failures = [];
  for (const [theme, tokens] of [["dark", dark], ["light", light]]) {
    for (const text of TEXT_TOKENS) {
      for (const surface of SURFACES) {
        const ratio = contrast(tokens[text], tokens[surface]);
        if (ratio < 4.5) failures.push(`${theme}: ${text} on ${surface} = ${ratio.toFixed(2)}`);
      }
    }
  }
  assert.deepEqual(failures, []);
  assert.ok(contrast("#ffffff", dark["--accent-solid"]) >= 4.5, "--text-on-accent must be legible on --accent-solid");
});

test("market quotes remain readable over normal, selected and hovered rows, badges and depth bars", () => {
  const css = readFileSync(TOKENS, "utf8");
  const dark = blockDeclarations(css, ":root");
  const light = { ...dark, ...blockDeclarations(css, "[data-theme='light']") };
  const mix = (top, base, alpha) => "#" + [1, 3, 5].map(i => {
    const channel = color => parseInt(color.slice(i, i + 2), 16);
    return Math.round(channel(top) * alpha + channel(base) * (1 - alpha)).toString(16).padStart(2, "0");
  }).join("");
  for (const [theme, colors] of Object.entries({ dark, light })) {
    const base = colors["--surface-1"];
    const selected = mix(colors["--accent-blue"], base, 0.06);
    for (const hue of ["green", "red"]) {
      const key = `--quote-${hue}`;
      const depthColor = theme === "light"
        ? (hue === "green" ? "#16a34a" : "#dc2626")
        : colors[hue === "green" ? "--candle-up" : "--candle-down"];
      const onDepth = colors[key + "-on-tint"];
      const hoverInk = mix(onDepth, colors["--text-primary"], 0.96);
      assert.ok(contrast(onDepth, mix(depthColor, base, 0.11)) >= 4.5, `${theme} ${hue} depth`);
      assert.ok(contrast(hoverInk, mix(depthColor, colors["--surface-hover"], 0.11)) >= 4.5, `${theme} ${hue} hovered depth`);
      for (const background of [base, selected, colors["--surface-hover"]]) {
        const ink = background === colors["--surface-hover"] ? colors[key + "-hover"] ?? colors[key] : colors[key];
        const tint = mix(ink, background, 0.09);
        assert.ok(contrast(ink, background) >= 4.5, `${theme} ${hue} price on ${background}`);
        assert.ok(contrast(colors[key + "-on-tint"], tint) >= 4.5, `${theme} ${hue} percentage on ${tint}`);
      }
    }
  }
});

test("Chinese text never falls back to a Korean font", () => {
  const css = readFileSync(TOKENS, "utf8");
  const root = css.match(/:root\s*\{([^}]*)\}/)?.[1] ?? "";
  const stacks = [...root.matchAll(/--font-(?:sans|cjk):([^;]*);/g)].map(([, value]) => value).join(" ");
  assert.match(stacks, /'IBM Plex Sans'/, "the interface font comes first");
  assert.match(stacks, /'PingFang SC'.*'Microsoft YaHei'/, "Simplified Chinese stack is the default CJK stack");
  assert.doesNotMatch(stacks, /Malgun Gothic|Apple SD Gothic Neo|Noto Sans KR/, "Korean fonts belong only under :lang(ko)");
  assert.match(css, /:root:lang\(ko\)\s*\{[^}]*Apple SD Gothic Neo/);
});

test("stylesheets never set text below the 11px floor except through the size tokens", () => {
  const offenders = styleSources().flatMap((path) => {
    const css = readFileSync(path, "utf8");
    return [...css.matchAll(/font(?:-size)?:\s*(?:\d{3}\s+|italic\s+|normal\s+)*(\d+(?:\.\d+)?)px/g)]
      .filter(([, size]) => Number(size) < 11)
      .map(([declaration]) => `${relative(SRC, path)}: ${declaration}`);
  });
  assert.deepEqual(offenders, [], "use var(--font-size-xs), or var(--font-size-2xs) for count badges and key caps");
});

test("raw color literals outside tokens.css do not grow", () => {
  let hex = 0;
  let rgb = 0;
  for (const path of styleSources()) {
    const css = readFileSync(path, "utf8");
    hex += (css.match(/#[0-9a-f]{3,8}\b/gi) ?? []).length;
    rgb += (css.match(/rgba?\(/g) ?? []).length;
  }
  assert.ok(hex <= MAX_RAW_HEX, `${hex} raw hex colors (max ${MAX_RAW_HEX}); use a token from src/styles/tokens.css`);
  assert.ok(rgb <= MAX_RAW_RGB, `${rgb} raw rgb()/rgba() colors (max ${MAX_RAW_RGB}); use a token or color-mix() with one`);
});

test("component inline styles use tokens instead of hard-coded colors", () => {
  const sources = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === "__tests__" ? [] : sources(path);
    return entry.name.endsWith(".tsx") && !entry.name.endsWith("Styles.tsx") ? [path] : [];
  });
  const offenders = sources(SRC).flatMap((path) => [...readFileSync(path, "utf8").matchAll(
    /\b(?:color|background|backgroundColor|borderColor|border)\s*:\s*["'](?:#[0-9a-fA-F]{3,8}|rgba?\()/g,
  )].map((match) => `${relative(SRC, path)}: ${match[0]}`));
  assert.deepEqual(offenders, [], "use var(--token) in inline styles; SVG presentation attributes are exempt");
});

test("app-level stacking uses the z-index layer tokens", () => {
  const offenders = styleSources().flatMap((path) => {
    const css = readFileSync(path, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    return [...css.matchAll(/z-index:\s*(-?\d+)/g)]
      .filter(([, value]) => Number(value) >= 50)
      .map(([declaration]) => `${relative(SRC, path)}: ${declaration}`);
  });
  assert.deepEqual(offenders, [], "use var(--z-rail|topbar|panel|overlay|modal|toast|menu), optionally with calc() offsets");
});
