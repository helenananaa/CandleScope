import assert from "node:assert/strict";
import test from "node:test";

import {
  buildCanvasCropPlan,
  buildExportOptionsKey,
  canvasToBlob,
  normalizeExportOptions,
  pagePreviewFrame,
  renderExportImage,
} from "../exportService.js";

test("page preview re-encodes the fixed canvas only while the drawing and capture settings match", async () => {
  class Page {
    width = 800;
    getBoundingClientRect() { return { width: this.width, height: 500 }; }
  }
  const globals = { HTMLElement: Page, window: { devicePixelRatio: 1 } };
  const descriptors = new Map(Object.keys(globals).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  try {
    for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, { configurable: true, value });
    const page = new Page();
    const options = normalizeExportOptions({ scope: "page", backgroundColor: "#ffffff", pageElement: page });
    const target = { scopeKey: "BTC", documentRevision: 1, pageTargetsKey: "cells-1" };
    const frame = pagePreviewFrame(null, options, false, target, null);
    assert.ok(frame);
    const events: string[] = [];
    frame.canvas = {
      width: 1600, height: 1000,
      toBlob(callback: BlobCallback, type: string, quality: number) {
        events.push(type, String(quality));
        callback(new Blob(["pixels"], { type }));
      },
    } as HTMLCanvasElement;
    const webp = normalizeExportOptions({ ...options, format: "webp", quality: 0.73 });
    const reused = pagePreviewFrame(frame, webp, false, { ...target }, null);
    assert.equal(reused, frame);
    const result = await renderExportImage(null, webp, {
      pageFrame: reused, afterCapture: () => { events.push("validate"); },
    });
    assert.deepEqual(events, ["validate", "image/webp", "0.73"]);
    assert.match(result.filename, /\.webp$/);
    assert.equal(result.optionsKey, buildExportOptionsKey(webp));
    await assert.rejects(renderExportImage(null, webp, {
      pageFrame: reused, afterCapture: () => { throw new Error("stale drawing"); },
    }), /stale drawing/);
    assert.equal(events.length, 3);
    for (const changed of [{ documentRevision: 2 }, { scopeKey: "ETH" }, { pageTargetsKey: "cells-2" }]) {
      assert.notEqual(pagePreviewFrame(frame, options, false, { ...target, ...changed }, null), frame);
    }
    for (const change of [{ scale: 3 }, { watermarkEnabled: true }, { backgroundColor: "transparent" }, { hideDrawings: true }]) {
      assert.notEqual(pagePreviewFrame(frame, { ...options, ...change }, false, target, null), frame);
    }
    assert.notEqual(pagePreviewFrame(frame, options, true, target, null), frame);
    assert.equal(pagePreviewFrame(frame, { ...options, scope: "chart" }, false, target, null), null);
    page.width++;
    assert.notEqual(pagePreviewFrame(frame, options, false, target, null), frame);
  } finally {
    for (const [key, descriptor] of descriptors) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  }
});

test("main pane crop plan converts CSS pixels into captured canvas pixels", () => {
  assert.deepEqual(buildCanvasCropPlan({
    sourceWidth: 1800,
    sourceHeight: 1000,
    targetWidth: 900,
    targetHeight: 500,
    cropRect: { x: 0, y: 0, width: 900, height: 320 },
  }), {
    sx: 0,
    sy: 0,
    sw: 1800,
    sh: 640,
  });

  assert.deepEqual(buildCanvasCropPlan({
    sourceWidth: 1600,
    sourceHeight: 900,
    targetWidth: 800,
    targetHeight: 450,
    cropRect: { x: 100, y: 50, width: 500, height: 250 },
  }), {
    sx: 200,
    sy: 100,
    sw: 1000,
    sh: 500,
  });
});

test("invalid crop geometry leaves the captured canvas uncropped", () => {
  assert.equal(buildCanvasCropPlan({
    sourceWidth: 1800,
    sourceHeight: 1000,
    targetWidth: 900,
    targetHeight: 500,
    cropRect: null,
  }), null);
  assert.equal(buildCanvasCropPlan({
    sourceWidth: 1800,
    sourceHeight: 1000,
    targetWidth: 0,
    targetHeight: 500,
    cropRect: { x: 0, y: 0, width: 900, height: 320 },
  }), null);
});

test("export options key invalidates a preview when the resolved theme changes", () => {
  const darkKey = buildExportOptionsKey({
    format: "png",
    backgroundColor: "auto",
    metadata: { symbol: "BTCUSDT", interval: "1h", theme: "dark" },
  });
  const lightKey = buildExportOptionsKey({
    format: "png",
    backgroundColor: "auto",
    metadata: { symbol: "BTCUSDT", interval: "1h", theme: "light" },
  });

  assert.notEqual(darkKey, lightKey);
});

test("JPEG export normalizes an impossible transparent background", () => {
  assert.equal(normalizeExportOptions({
    format: "jpeg",
    backgroundColor: "transparent",
  }).backgroundColor, "auto");
  assert.equal(normalizeExportOptions({
    format: "png",
    backgroundColor: "transparent",
  }).backgroundColor, "transparent");
  assert.equal(normalizeExportOptions({
    format: "webp",
    backgroundColor: "transparent",
  }).backgroundColor, "transparent");
});

test("canvasToBlob requests and returns the exact selected MIME type", async () => {
  let request: { type?: string; quality?: number } | null = null;
  const canvas: Pick<HTMLCanvasElement, "toBlob"> = {
    toBlob(callback: BlobCallback, type?: string, quality?: number) {
      request = {
        ...(type === undefined ? {} : { type }),
        ...(quality === undefined ? {} : { quality }),
      };
      callback(new Blob(["jpeg"], type === undefined ? {} : { type }));
    },
  };

  const blob = await canvasToBlob(canvas, "jpeg", 0.81);
  assert.deepEqual(request, { type: "image/jpeg", quality: 0.81 });
  assert.equal(blob.type, "image/jpeg");
});

test("canvasToBlob omits quality for PNG and rejects browser format fallback", async () => {
  let pngRequest: { type?: string; quality?: number } | null = null;
  const pngCanvas: Pick<HTMLCanvasElement, "toBlob"> = {
    toBlob(callback: BlobCallback, type?: string, quality?: number) {
      pngRequest = {
        ...(type === undefined ? {} : { type }),
        ...(quality === undefined ? {} : { quality }),
      };
      callback(new Blob(["png"], type === undefined ? {} : { type }));
    },
  };
  await canvasToBlob(pngCanvas, "png", 0.5);
  assert.deepEqual(pngRequest, { type: "image/png" });

  const fallbackCanvas: Pick<HTMLCanvasElement, "toBlob"> = {
    toBlob(callback: BlobCallback) {
      callback(new Blob(["fallback"], { type: "image/png" }));
    },
  };
  await assert.rejects(
    canvasToBlob(fallbackCanvas, "webp", 0.92),
    /expected image\/webp|\u671f\u671b image\/webp/,
  );
});
