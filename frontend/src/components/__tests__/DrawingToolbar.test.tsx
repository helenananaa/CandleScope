import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { getLocale, setLocale, setLocaleAsync } from "../../i18n/index.js";
import DrawingToolbar from "../DrawingToolbar.js";
import { LINE_VARIANTS } from "../drawing/drawingToolbarDefinitions.js";

function buttonTag(html: string, attribute: string): string {
  return html.match(new RegExp(`<button[^>]*${attribute}[^>]*>`))?.[0] ?? "";
}

function renderInEnglish(element: React.ReactNode): string {
  const previousLocale = getLocale();
  try {
    setLocale("en");
    return renderToStaticMarkup(element);
  } finally {
    setLocale(previousLocale);
  }
}

test("drawing tool tips follow the six added interface languages", async () => {
  const previousLocale = getLocale();
  try {
    for (const [locale, eraser, text] of [
      ["de", "Radierer", "Textnotiz"],
      ["it", "Gomma", "Nota di testo"],
      ["id", "Penghapus", "Catatan teks"],
      ["tr", "Silgi", "Metin notu"],
      ["vi", "Tẩy", "Ghi chú văn bản"],
      ["pl", "Gumka", "Notatka tekstowa"],
    ] as const) {
      await setLocaleAsync(locale);
      const html = renderToStaticMarkup(
        <DrawingToolbar
          activeTool="cursor-crosshair"
          penColor="#f59e0b"
          penSize={2}
          onClearAll={() => {}}
          onToggleDrawingsHidden={() => {}}
          onPositionSizeChange={() => {}}
        />,
      );
      assert.ok(buttonTag(html, 'data-drawing-tool="eraser"').includes(`title="${eraser}"`));
      assert.ok(buttonTag(html, 'data-drawing-tool="text"').includes(`title="${text}"`));
      assert.doesNotMatch(buttonTag(html, 'data-drawing-tool="fibonacci"'), /right-click|double-click/);
    }
  } finally {
    setLocale(previousLocale);
  }
});

test("engine wait disables drawing tools without hiding chart, cursor, or export controls", () => {
  const html = renderInEnglish(
    <DrawingToolbar
      activeTool="cursor-crosshair"
      drawingInteractionReady={false}
      penColor="#f59e0b"
      penSize={2}
      selectedDrawing={{ id: "line-1", type: "line", color: "#f59e0b", lineWidth: 2 }}
      onClearAll={() => {}}
      onToggleDrawingsHidden={() => {}}
      onPositionSizeChange={() => {}}
    />,
  );

  assert.match(html, /data-drawing-toolbar-state="waiting-for-engine"/);
  assert.match(buttonTag(html, 'data-drawing-tool="pen"'), /disabled=""/);
  assert.doesNotMatch(buttonTag(html, 'data-chart-type="candlestick"'), /disabled=""/);
  assert.doesNotMatch(buttonTag(html, 'data-drawing-tool="cursor"'), /disabled=""/);
  assert.doesNotMatch(buttonTag(html, 'data-drawing-action="export"'), /disabled=""/);
  assert.doesNotMatch(buttonTag(html, 'title="Snap enabled'), /disabled=""/);
  assert.doesNotMatch(html, /title="Line color"/);
});

test("stroke tools show a single color and width trigger instead of an always-visible picker and slider", () => {
  for (const tool of ["pen", "highlighter", "line-arrow", "path-line", "shape-rectangle", "fibonacci", "measure-price-time"] as const) {
    const size = tool === "highlighter" ? 20 : 3;
    const html = renderInEnglish(<DrawingToolbar activeTool={tool} penColor="#f59e0b" penSize={size}
      onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    const trigger = buttonTag(html, 'data-drawing-action="stroke-style"');
    assert.match(trigger, /aria-haspopup="dialog"/, tool);
    assert.match(trigger, /aria-expanded="false"/, tool);
    assert.ok(trigger.includes("#f59e0b") && trigger.includes(`${size}px`), tool);
    assert.equal(html.match(/data-drawing-action="stroke-style"/g)?.length, 1);
    assert.doesNotMatch(html, /drawing-size-slider|drawing-color-picker/);
  }
});

test("cursor and inline text leave style controls out of the sidebar", () => {
  for (const tool of ["cursor-default", "text"] as const) {
    const html = renderInEnglish(<DrawingToolbar activeTool={tool} penColor="#3b82f6" penSize={2}
      onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    assert.doesNotMatch(html, /data-drawing-action="stroke-style"/);
    assert.doesNotMatch(html, /drawing-font-size-select|drawing-color-picker/);
  }
});

test("continuous drawing toggle exposes its selected state beside the snap toggle", () => {
  const html = renderInEnglish(
    <DrawingToolbar
      activeTool="line-segment"
      drawingContinuousEnabled
      penColor="#f59e0b"
      penSize={2}
      onClearAll={() => {}}
      onToggleDrawingsHidden={() => {}}
      onPositionSizeChange={() => {}}
    />,
  );

  const button = buttonTag(html, 'data-drawing-tool="continuous"');
  assert.match(button, /class="ui-icon-btn drawing-tool-btn"/);
  assert.match(button, /aria-pressed="true"/);
  assert.match(button, /title="Continuous drawing enabled; stay on the selected tool after completing a drawing"/);
});

test("auto-select defaults off and reflects an enabled preference beside continuous drawing", () => {
  for (const enabled of [false, true]) {
    const html = renderInEnglish(<DrawingToolbar activeTool="cursor-default" drawingAutoSelectEnabled={enabled}
      penColor="#f59e0b" penSize={2} onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    const button = buttonTag(html, 'data-drawing-tool="auto-select"');
    assert.ok(button.includes('class="ui-icon-btn drawing-tool-btn"'));
    assert.ok(button.includes(`aria-pressed="${enabled}"`));
    assert.ok(button.includes(enabled ? "Auto-select enabled" : "Auto-select disabled"));
    assert.ok(html.indexOf('data-drawing-tool="continuous"') < html.indexOf('data-drawing-tool="auto-select"'));
  }
});

test("a single main ruler replaces the three line variants and recognizes older measuring tools", () => {
  assert.ok(!LINE_VARIANTS.some(item => item.id.startsWith("measure-")));
  for (const tool of ["cursor-default", "measure-price", "measure-time", "measure-price-time"] as const) {
    const html = renderInEnglish(<DrawingToolbar activeTool={tool} penColor="#f59e0b" penSize={2}
      onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    const button = buttonTag(html, 'data-drawing-tool="measure-price-time"');
    assert.ok(button.includes("Measure (drag or click two points)"));
    assert.ok(button.includes(`aria-pressed="${tool !== "cursor-default"}"`));
    assert.equal(html.match(/data-drawing-tool="measure-/g)?.length, 1);
    assert.ok(html.includes('data-drawing-tool="line-segment"'));
  }
});

test("both path tools have explicitly sized icons in the menu and main button", () => {
  for (const tool of ["path-line", "path-arrow"] as const) {
    const variant = LINE_VARIANTS.find(item => item.id === tool)!;
    assert.match(renderToStaticMarkup(<>{variant.icon}</>), /<svg width="18" height="18"/);
    const html = renderInEnglish(<DrawingToolbar activeTool={tool} penColor="#f59e0b" penSize={2}
      onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    assert.match(html.split(`data-drawing-tool="${tool}"`)[1]!.split("</button>")[0]!, /<svg width="18" height="18"/);
  }
});

test("arrow and parallel channel variants keep their own toolbar identity and translated title", () => {
  for (const [tool, label] of [["line-arrow", "Arrow"], ["channel-parallel", "Parallel channel"]] as const) {
    const html = renderInEnglish(<DrawingToolbar activeTool={tool} penColor="#f59e0b" penSize={2}
      onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    assert.ok(buttonTag(html, `data-drawing-tool="${tool}"`).includes(label));
  }
});

test("calculated drawing variants share one toolbar button with their own identity and title", () => {
  for (const [tool, label] of [
    ["fib-extension", "Fib extension"],
    ["anchored-vwap", "Anchored VWAP"],
    ["volume-profile", "Fixed range volume profile"],
    ["regression-channel", "Regression channel"],
  ] as const) {
    const html = renderInEnglish(<DrawingToolbar activeTool={tool} penColor="#f59e0b" penSize={2}
      onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
    const button = buttonTag(html, `data-drawing-tool="${tool}"`);
    assert.ok(button.includes(`${label} (right-click or double-click for other calculated drawings)`), tool);
    assert.doesNotMatch(button, /disabled=""/);
  }
  const idle = renderInEnglish(<DrawingToolbar activeTool={null} penColor="#f59e0b" penSize={2}
    onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />);
  assert.ok(buttonTag(idle, 'data-drawing-tool="fib-extension"'), "the group shows its first variant before any choice");
});

