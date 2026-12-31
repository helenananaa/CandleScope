import { act, createRef } from "react";
import { createRoot } from "react-dom/client";
import DrawingToolbar from "../../components/DrawingToolbar.js";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import type { ChartSurfaceHandle } from "../../chart-adapter/useChartSurfaceRuntime.js";
import { SeriesWindowStore } from "../market-data/window/seriesWindowStore.js";
import type { KlineBar } from "../market-data/marketDataTypes.js";
import type { DrawingToolId, SavedDrawing } from "./drawingTypes.js";
import { exportDrawingDocument } from "./core/drawingCodec.js";
import type { DrawingDocument } from "./core/drawingDocument.js";
import {
  createIndexedDbDrawingDocumentBackend, decodeDrawingDocumentRecord, DRAWING_DOCUMENT_DATABASE_NAME,
  DRAWING_DOCUMENT_STORE_NAME, encodeDrawingDocumentRecord,
} from "./persistence/drawingDocumentRepository.js";
import { renderExportImage } from "../export/exportService.js";
import "../../index.css";

function assert(value: unknown, message: string): asserts value { if (!value) throw new Error(message); }

async function verifyLayerStorage(document: DrawingDocument) {
  const encoded = encodeDrawingDocumentRecord(document);
  assert(encoded && encoded.chartIndex === 1, "Missing chart layer in snapshot");
  const scopeKey = `legacy-reader-${crypto.randomUUID()}`;
  const backend = createIndexedDbDrawingDocumentBackend();
  await backend.put({ ...encoded, scopeKey });
  assert(decodeDrawingDocumentRecord(await backend.get(scopeKey))?.chartIndex === 1, "Lost chart position in IndexedDB");
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DRAWING_DOCUMENT_DATABASE_NAME);
    request.onerror = () => reject(request.error ?? new Error("Could not open drawing database"));
    request.onsuccess = () => resolve(request.result);
  });
  try {
    const tx = db.transaction(DRAWING_DOCUMENT_STORE_NAME, "readwrite");
    const store = tx.objectStore(DRAWING_DOCUMENT_STORE_NAME);
    const read = store.get(scopeKey);
    read.onsuccess = () => {
      const previous: unknown = read.result;
      if (!previous || typeof previous !== "object") return tx.abort();
      store.put({ ...previous, documentRevision: encoded.documentRevision + 1 });
    };
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject(tx.error ?? new Error("Legacy drawing edit aborted"));
    });
    const primary: unknown = read.result;
    assert(primary && typeof primary === "object" && !Object.hasOwn(primary, "chartIndex")
      && decodeDrawingDocumentRecord(primary)?.entities.size === 1,
      "A legacy reader would reject the primary record");
    assert(decodeDrawingDocumentRecord(await backend.get(scopeKey))?.chartIndex === 0,
      "Outdated chart position was attached to a legacy edit");
  } finally { db.close(); }
}

/**
 * Real chart gestures, document history, export and IndexedDB for paths,
 * two-point arrows, parallel channels and rectangle zones.
 */
export async function checkAnnotationTools() {
  const host = document.createElement("div");
  host.style.cssText = "width:1000px;height:420px;position:relative;display:flex";
  document.body.append(host);
  let root = createRoot(host);
  const chart = createRef<ChartSurfaceHandle>();
  let tool: DrawingToolId | null = "line-arrow";
  let chartType: "candlestick" | "hollow-candlestick" | "renko" = "candlestick";
  let interval: "1m" | "5m" = "1m";
  const key = `qa-annotations-${crypto.randomUUID()}`;
  const store = new SeriesWindowStore({ seriesKey: key, intervalSeconds: 60 });
  const rows: KlineBar[] = Array.from({ length: 500 }, (_, i) => ({
    time: (1800000000 + i * 60) as KlineBar["time"], open: 100 + Math.sin(i / 9) * 4,
    high: 102 + Math.sin(i / 9) * 4, low: 98 + Math.sin(i / 9) * 4, close: 100.5 + Math.sin(i / 9) * 4, volume: 10,
  }));
  store.replace(rows);
  const coarse = new SeriesWindowStore({ seriesKey: `${key}:5m`, intervalSeconds: 300 });
  coarse.replace(Array.from({ length: 100 }, (_, i) => {
    const group = rows.slice(i * 5, i * 5 + 5);
    return { ...group[0]!, high: Math.max(...group.map((bar) => bar.high!)), low: Math.min(...group.map((bar) => bar.low!)), close: group[4]!.close, volume: 50 };
  }));
  const settle = async () => { await act(async () => { await new Promise(resolve => setTimeout(resolve, 100)); }); };
  const until = async (check: () => boolean, message: string) => {
    for (let i = 0; i < 80; i++) { if (check()) return; await settle(); }
    throw new Error(message);
  };
  const api = () => chart.current?.getDrawingPaneApis?.().get("main");
  const saved = (): SavedDrawing[] => exportDrawingDocument(api()!.objects!.getObjectDocument()) ?? [];
  const byType = <T extends SavedDrawing["type"]>(type: T) => saved().find((item) => item.type === type) as Extract<SavedDrawing, { type: T }> | undefined;
  const render = () => root.render(<div data-qa="chart" style={{ width: 1000, height: 420, position: "relative", display: "flex" }}>
    <SingleChartPanes ref={chart} chartType={chartType} renkoBoxSizeMode="traditional" renkoBoxSize={1}
      seriesStore={interval === "1m" ? store : coarse} symbol="FIXTURE" drawingKeyBase={key} interval={interval} datasetKey={`${key}:${interval}`}
      theme="dark" customBg="" upColor="#26a69a" downColor="#ef5350" subPanes={[]}
      drawingTool={tool} onDrawingToolChange={(value) => { tool = value; render(); }} drawingSnapEnabled={false} />
  </div>);
  const selectTool = async (next: DrawingToolId) => { tool = next; await act(async () => render()); await settle(); };
  const pointer = async (kind: string, x: number, y: number, buttons = 0) => {
    const box = host.querySelector('[data-qa="chart"] .chart-pane')!.getBoundingClientRect();
    const clientX = box.left + x, clientY = box.top + y;
    const target = document.elementFromPoint(clientX, clientY);
    assert(target, `Missing chart pointer target at ${x}, ${y}`);
    await act(async () => target.dispatchEvent(new PointerEvent(kind, { bubbles: true, cancelable: true, pointerId: 1, pointerType: "mouse", isPrimary: true, button: 0, buttons, clientX, clientY })));
    await settle();
  };
  const click = async (x: number, y: number) => { await pointer("pointermove", x, y); await pointer("pointerdown", x, y, 1); await pointer("pointerup", x, y); };
  try {
    await act(async () => render());
    await until(() => !!api()?.control?.isReady(), "Drawing control not ready");

    // Compare exported pixels, not just a document flag. A solid magenta line
    // must disappear under candles but remain visible in the gaps between them.
    const probeColor = "#ff00ff";
    const layerDoc = () => api()!.objects!.getObjectDocument();
    const sampleLine = async () => {
      const lease = await chart.current!.prepareExport();
      assert(lease, "Could not prepare the layered chart for export");
      try {
        const { blob } = await renderExportImage({ rootElement: host }, {
          scale: 1, format: "png", includeContext: false, watermarkEnabled: false,
        });
        const bitmap = await createImageBitmap(blob);
        const canvas = document.createElement("canvas");
        canvas.width = bitmap.width; canvas.height = bitmap.height;
        const context = canvas.getContext("2d")!;
        context.drawImage(bitmap, 0, 0);
        bitmap.close();
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
        let magenta = 0;
        for (let i = 0; i < pixels.length; i += 4) {
          if (pixels[i]! > 235 && pixels[i + 1]! < 20 && pixels[i + 2]! > 235) magenta++;
        }
        return magenta;
      } finally { await lease.restore(); }
    };
    await act(async () => {
      api()!.control!.applyCommands([{ type: "create", entity: {
        id: "overlap", kind: "line",
        geometry: { kind: "line", lineType: "line-segment", dataPoints: [
          { time: Number(rows[0]!.time), price: 100.25 }, { time: Number(rows.at(-1)!.time), price: 100.25 },
        ] },
        style: { kind: "line", color: probeColor, lineWidth: 8 },
      } }], layerDoc().scopeKey, layerDoc().documentRevision);
    });
    await settle();
    const inFront = await sampleLine();
    const blur = async () => {
      await act(async () => { window.dispatchEvent(new Event("blur")); });
      await settle();
    };
    const beforeBlur = layerDoc();
    await blur();
    assert(layerDoc() === beforeBlur && await sampleLine() === inFront, "Idle blur changed the drawing");
    const layers = host.querySelector<HTMLButtonElement>(".drawing-object-trigger")!;
    const layerKey = async (element: HTMLElement, key: string, ctrlKey = false) => {
      await act(async () => { element.dispatchEvent(new KeyboardEvent("keydown", { key, ctrlKey, bubbles: true, cancelable: true })); });
      await settle();
    };
    await act(async () => layers.click());
    await settle();
    const panel = host.querySelector<HTMLDialogElement>(".drawing-object-panel[open]")!;
    const grip = panel.querySelector<HTMLButtonElement>("[data-chart-layer] .drawing-layer-grip")!;
    assert(grip && panel.querySelectorAll("[data-chart-layer] button").length === 1, "Chart has drawing-only actions");
    await layerKey(grip, "ArrowUp");
    assert(layerDoc().chartIndex === 1 && panel.querySelector("li")?.hasAttribute("data-chart-layer"), "Moving chart layer failed");
    await layerKey(panel.querySelector("input")!, "z", true);
    assert(layerDoc().chartIndex === 1, "Undo in search changed the drawings");
    await layerKey(grip, "z", true);
    assert(layerDoc().chartIndex === 0, "Panel undo failed");
    await layerKey(grip, "y", true);
    assert(layerDoc().chartIndex === 1, "Panel redo failed");
    await act(async () => panel.querySelector<HTMLButtonElement>(".drawing-properties-header button")!.click());
    await settle();
    const behind = await sampleLine();
    assert(behind > 100 && behind < inFront, `Export lost chart occlusion: ${behind} / ${inFront}`);
    await verifyLayerStorage(layerDoc());
    await layerKey(layers, "z", true);
    assert(layerDoc().chartIndex === 0 && await sampleLine() === inFront, "Undo did not restore foreground pixels");
    await act(async () => { assert(api()!.control!.history("undo"), "Fixture cleanup failed"); });
    await settle();

    // Repeated chart paints of an already empty document can be ignored.
    // An export after moving the viewport still needs a fresh exact receipt,
    // and the path gestures below must accept their first click.
    const emptyView = chart.current!.getVisibleRange()?.time;
    assert(emptyView && !layerDoc().entities.size, "Expected an empty chart before panning");
    for (const offset of [-180, -60, -120]) {
      await act(async () => {
        assert(chart.current!.setLinkedVisibleTimeRange({
          from: emptyView.from + offset, to: emptyView.to + offset,
        }), "Empty viewport could not move");
      });
      await settle();
    }
    assert(api()?.control?.isReady(), "An empty pan disabled drawing interaction");
    assert(await sampleLine() === 0, "Export replayed the removed drawing after a pan");
    assert(api()?.control?.isReady(), "Drawing interaction did not recover after empty export");

    const press = async (key: string) => {
      await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true })); });
      await settle();
    };
    await selectTool("path-line");
    await click(600, 240);
    await click(650, 215);
    await press("Escape");
    assert(saved().length === 0, "Esc committed a path draft");
    await selectTool("path-line");
    await click(460, 130); await click(525, 180);
    await blur();
    assert(saved().length === 0, "Losing focus committed a path draft");
    for (const variant of ["path-line", "path-arrow"] as const) {
      await selectTool(variant);
      if (variant === "path-line") {
        // No export barrier or tool change between this pan and the first vertex.
        await act(async () => {
          assert(chart.current!.setLinkedVisibleTimeRange(emptyView), "Could not restore the empty view");
        });
        await settle();
      }
      await click(460, 130); await click(525, 180); await click(580, 150);
      await pointer("pointermove", 700, 255);
      await pointer("contextmenu", 700, 255);
      const completed = byType("path");
      assert(completed?.dataPoints.length === 3 && !!completed.arrowEnd === (variant === "path-arrow"),
        "Right-click must finish at the last fixed vertex");
      assert(!document.querySelector('[role="menu"]'), "Finishing a path opened a menu");
      await act(async () => { assert(api()?.control?.history("undo"), "Path undo rejected"); });
      await settle();
      assert(saved().length === 0, "Finishing a path must be one undo step");
    }
    await selectTool("path-arrow");
    await click(600, 240);
    await click(600, 195);
    await click(675, 230);
    await press("Backspace");
    await click(450, 260);
    await click(450, 260);
    await pointer("dblclick", 450, 260);
    const path = byType("path");
    assert(path?.id && path.arrowEnd && path.dataPoints.length === 3, `Double-click must commit one terminal vertex: ${JSON.stringify(path)}, tool ${tool}`);
    const [a, b, c] = path.dataPoints;
    assert(a && b && c && a.time === b.time && a.price !== b.price && c.time! < b.time!, "Vertical and backward segments lost their source coordinates");
    const history = async (action: "undo" | "redo") => {
      await act(async () => { assert(api()?.control?.history(action), action + " rejected"); }); await settle();
    };
    await history("undo");
    assert(!byType("path"), "Creating a path must be one undo step");
    await history("redo");
    await selectTool("path-arrow");
    await pointer("pointerdown", 600, 195, 1);
    await pointer("pointermove", 620, 185, 1);
    await pointer("pointerup", 620, 185);
    const moved = byType("path")!;
    assert(moved.dataPoints[1]!.price !== b.price && moved.dataPoints[0]!.price === a.price && moved.dataPoints[2]!.price === c.price, "Dragging a vertex must only edit that vertex");
    await history("undo");
    assert(JSON.stringify(byType("path")) === JSON.stringify(path), "Undo did not restore the dragged vertex");
    const menuAction = async (x: number, y: number) => {
      await pointer("contextmenu", x, y);
      const item = document.querySelector<HTMLButtonElement>('[role="menu"] [role="menuitem"]');
      assert(item, "Missing path context menu");
      await act(async () => item.click()); await settle();
    };
    await menuAction(600, 218);
    assert(byType("path")?.dataPoints.length === 4, "Segment menu did not insert a vertex");
    await menuAction(600, 218);
    assert(JSON.stringify(byType("path")) === JSON.stringify(path), "Vertex menu did not remove the inserted vertex");
    await pointer("pointerdown", 525, 228, 1);
    await pointer("pointermove", 545, 244, 1);
    await pointer("pointerup", 545, 244);
    const translated = byType("path")!;
    assert(translated.dataPoints.every((p, i) => p.time !== path.dataPoints[i]?.time && p.price !== path.dataPoints[i]?.price),
      "Dragging a segment must translate every vertex");
    await history("undo");
    assert(JSON.stringify(byType("path")) === JSON.stringify(path), "Segment drag must undo in one step");
    await selectTool("path-line");
    await click(420, 265); await click(680, 295);
    await pointer("pointermove", 680, 240);
    await press("Enter");
    const plain = saved().filter(item => item.type === "path").find(item => item.id !== path.id);
    assert(plain?.type === "path" && !plain.arrowEnd && plain.dataPoints.length === 2, "Enter appended the hover or lost the plain variant");
    await pointer("contextmenu", 420, 265);
    assert(document.querySelector<HTMLButtonElement>('[role="menu"] [role="menuitem"]')?.disabled,
      "A two-point path must retain both endpoints");
    await press("Escape");
    await act(async () => { assert(api()?.objects?.updateObject(plain.id!, { arrowEnd: true }), "Arrow toggle rejected"); }); await settle();
    assert(saved().some(item => item.id === plain.id && item.type === "path" && item.arrowEnd), "Arrow style did not change");
    await selectTool("line-arrow");

    // Arrow: two clicks produce an ordinary segment with an arrowhead flag.
    await click(80, 330); await click(260, 250);
    await until(() => saved().length === 3, "Two clicks did not create an arrow");
    const arrow = byType("line");
    assert(arrow?.lineType === "line-segment" && arrow.arrowEnd === true, "Arrow was not saved as a flagged segment");
    await pointer("contextmenu", 170, 290);
    const below = document.querySelectorAll<HTMLButtonElement>('[role="menu"] [role="menuitem"]')[1];
    assert(below && !below.disabled, "Missing move-below-chart command on arrow");
    await act(async () => below.click()); await settle();
    assert(layerDoc().chartIndex === 1 && layerDoc().zOrder[0] === arrow.id, "Arrow stayed above chart");
    await history("undo");
    assert(layerDoc().chartIndex === 0 && layerDoc().zOrder.at(-1) === arrow.id, "Layer change needs one undo");

    // Channel: the second click must not commit; the third sets the width.
    await selectTool("channel-parallel");
    await click(320, 300); await click(700, 200);
    assert(saved().length === 3, "Channel committed after only two clicks");
    await click(510, 150);
    await until(() => saved().length === 4, "Third click did not create a channel");
    const channel = byType("channel");
    assert(channel?.dataPoints.length === 3, "Channel did not keep three anchors");
    const [start, end, through] = channel.dataPoints;
    assert(start && end && through && through.price > end.price, "Channel width anchor is not above the baseline");

    // Width handle: midpoint of the parallel line. Dragging it moves only anchor 2.
    const baselineYAtThrough = 300 + ((510 - 320) * (200 - 300)) / (700 - 320);
    const handle = { x: (320 + 700) / 2, y: (300 + 200) / 2 + (150 - baselineYAtThrough) };
    await selectTool("channel-parallel");
    await pointer("pointerdown", handle.x, handle.y, 1);
    await pointer("pointermove", handle.x, handle.y - 30, 1);
    await pointer("pointerup", handle.x, handle.y - 30);
    const widened = byType("channel");
    assert(widened && JSON.stringify(widened.dataPoints.slice(0, 2)) === JSON.stringify(channel.dataPoints.slice(0, 2)), "Width drag moved the baseline");
    assert(widened.dataPoints[2]!.price > through.price, "Width drag did not widen the channel");

    // Callout: the first click fixes the target, the second places the box and opens the editor.
    await selectTool("callout");
    await click(730, 300);
    assert(saved().length === 4, "A callout committed before its box was placed");
    await click(745, 200);
    const editor = await (async () => {
      for (let i = 0; i < 40; i++) {
        const area = document.querySelector<HTMLTextAreaElement>(".text-edit-overlay textarea");
        if (area) return area;
        await settle();
      }
      throw new Error("The callout did not open its text editor");
    })();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(editor, "Breakout");
      editor.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { editor.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })); });
    await until(() => saved().length === 5, "Committing the callout text did not create it");
    // The editor stays until the committed scene paints, then the tool returns to the cursor.
    await until(() => !document.querySelector(".text-edit-overlay") && tool === null,
      "The callout editor did not hand back to the cursor");
    const calloutDrawing = saved().find((item) => item.type === "text" && item.target);
    assert(calloutDrawing?.type === "text" && calloutDrawing.text === "Breakout" && calloutDrawing.target
      && calloutDrawing.dataPoint && calloutDrawing.target.price < calloutDrawing.dataPoint.price,
      `Callout lost its text or target: ${JSON.stringify(calloutDrawing)}`);

    // Dragging the target dot moves only the target.
    await selectTool("callout");
    await pointer("pointerdown", 730, 300, 1);
    await pointer("pointermove", 715, 285, 1);
    await pointer("pointerup", 715, 285);
    const aimed = saved().find((item) => item.id === calloutDrawing.id);
    assert(aimed?.type === "text" && JSON.stringify(aimed.dataPoint) === JSON.stringify(calloutDrawing.dataPoint)
      && aimed.target && aimed.target.time !== calloutDrawing.target.time,
      `Dragging the target moved the box or missed: ${JSON.stringify(aimed)}`);
    await history("undo");
    assert(JSON.stringify(saved().find((item) => item.id === calloutDrawing.id)) === JSON.stringify(calloutDrawing),
      "Undo did not restore the callout target");

    // Price label: one click; the label shows its anchor price and moves as one anchor.
    await selectTool("price-label");
    await click(720, 150);
    await until(() => saved().length === 6, "One click did not create a price label");
    const priceLabel = saved().find((item) => item.type === "text" && item.priceLabel);
    assert(priceLabel?.type === "text" && priceLabel.dataPoint && !priceLabel.target, "Price label was not saved as one anchor");
    await selectTool("price-label");
    // The selected object's toolbar sits along the top edge; grab the label below it.
    await pointer("pointerdown", 720, 150, 1);
    await pointer("pointermove", 720, 170, 1);
    await pointer("pointerup", 720, 170);
    const relabelled = saved().find((item) => item.id === priceLabel.id);
    assert(relabelled?.type === "text" && relabelled.dataPoint && relabelled.dataPoint.price < priceLabel.dataPoint.price,
      "Dragging the price label pointer did not move its anchor");
    await history("undo");

    // Rectangle zone options go through the same property command path as the panel.
    await selectTool("shape-rectangle");
    await click(90, 60); await click(240, 140);
    await until(() => saved().length === 7, "Two clicks did not create a rectangle");
    const rectangle = byType("shape");
    assert(rectangle?.id, "Missing rectangle");
    await act(async () => { assert(api()?.objects?.updateObject(rectangle.id!, { extendRight: true, midline: true, priceLabels: true, label: "Demand" }), "Zone options rejected"); });
    await settle();
    const zone = byType("shape");
    assert(zone?.extendRight === true && zone.midline === true && zone.priceLabels === true && zone.label === "Demand", "Zone options did not persist");
    assert(JSON.stringify(zone.dataPoints) === JSON.stringify(rectangle.dataPoints), "Extending a zone rewrote its anchors");

    const before = saved();

    // Undo/redo, interval switch and IndexedDB remount must keep exact source payloads.
    await act(async () => { assert(api()?.control?.history("undo"), "Undo rejected"); }); await settle();
    assert(byType("shape")?.extendRight !== true, "Undo did not revert zone options");
    await act(async () => { assert(api()?.control?.history("redo"), "Redo rejected"); }); await settle();
    assert(JSON.stringify(saved()) === JSON.stringify(before), "Redo changed the drawings");
    await selectTool("cursor-default");
    // An uncommitted note must track its data anchor when the chart zooms.
    await selectTool("text");
    await click(380, 95);
    const overlay = host.querySelector<HTMLElement>(".text-edit-overlay");
    assert(overlay, "Missing uncommitted note");
    await settle();
    const note = overlay.querySelector("textarea")!;
    const initialWidth = note.offsetWidth;
    const initialHeight = note.offsetHeight;
    const lineHeight = Number.parseFloat(getComputedStyle(note).lineHeight);
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(note, "回踩前高，观察下一根 K 线。".repeat(4));
      note.dispatchEvent(new Event("input", { bubbles: true }));
    });
    // Different CJK fallback fonts fit different numbers of characters per line.
    // Two lines at 14px and 1.3 line height can round to exactly 48px with padding.
    assert(note.offsetWidth > initialWidth && note.offsetHeight >= initialHeight + Math.floor(lineHeight)
      && note.scrollWidth <= note.clientWidth && note.scrollHeight <= note.clientHeight,
      `Note failed to grow and wrap: ${initialWidth}x${initialHeight} -> ${note.clientWidth}x${note.clientHeight}, `
      + `content ${note.scrollWidth}x${note.scrollHeight}, line height ${lineHeight}`);
    note.setSelectionRange(2, 4);
    await act(async () => {
      note.dispatchEvent(new KeyboardEvent("keydown", { key: "b", ctrlKey: true, bubbles: true, cancelable: true }));
      note.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, isComposing: true, bubbles: true }));
    });
    assert(note.isConnected && note.style.fontWeight === "bold" && note.selectionStart === 2 && note.selectionEnd === 4,
      "Formatting or IME confirmation dismissed the note or reset its selection");
    assert(JSON.stringify(saved()) === JSON.stringify(before), "A draft leaked into the document");
    const left = overlay.getBoundingClientRect().left;
    const spacing = chart.current!.getVisibleRange()?.barSpacing;
    const pane = host.querySelector<HTMLElement>(".chart-pane")!;
    const rect = pane.getBoundingClientRect();
    const clientX = rect.left + 760, clientY = rect.top + 280;
    const canvas = document.elementFromPoint(clientX, clientY)!;
    await act(async () => canvas.dispatchEvent(new WheelEvent("wheel", {
      bubbles: true, cancelable: true, clientX, clientY, deltaY: -100,
    })));
    await until(() => chart.current!.getVisibleRange()?.barSpacing !== spacing, "Wheel did not zoom");
    await until(() => overlay.isConnected && overlay.getBoundingClientRect().left < left - 1, "Text editor stayed at its pre-zoom position");
    await act(async () => overlay.querySelector("textarea")!.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }),
    ));
    await selectTool("cursor-default");
    interval = "5m"; await act(async () => render()); await settle();
    await until(() => !!api()?.control?.isReady(), "Interval switch did not settle");
    assert(JSON.stringify(saved()) === JSON.stringify(before), "Interval switch altered source coordinates");
    await act(async () => root.unmount()); await settle();
    root = createRoot(host); await act(async () => render());
    await until(() => saved().length === 7 && !!api()?.control?.isReady(), "Remount did not restore the drawings");
    assert(JSON.stringify(saved()) === JSON.stringify(before), "Restored drawings differ from saved source");
    const exported = await chart.current!.prepareExport();
    assert(exported, "Drawing export could not synchronize the new tools");
    await exported.restore();

    // A native popover opens before React receives toggle. Its unplaced frame
    // must never cover the app logo, even on the first click for a new color.
    await act(async () => { assert(api()?.objects?.selectObject(rectangle.id!), "Could not select zone"); });
    await settle();
    const color = host.querySelector<HTMLButtonElement>(".selected-drawing-style-bar-main .drawing-color-control > button");
    const palette = color?.parentElement?.querySelector<HTMLElement>(".drawing-color-popover");
    assert(color && palette, "Missing drawing palette");
    await act(async () => {
      color.click();
      const box = palette.getBoundingClientRect();
      assert(getComputedStyle(palette).visibility === "hidden" || (box.left > 0 && box.top > 0),
        "Unplaced palette flashed at the viewport origin");
    });
    await until(() => palette.matches(":popover-open") && getComputedStyle(palette).visibility === "visible"
      && palette.getBoundingClientRect().left > 0, "Palette never appeared beside the control");
    await act(async () => palette.hidePopover());
    await settle();

    // The floating editor can overlap the axis. A native dblclick reaches the
    // chart wrapper before React stops it at the toolbar.
    const chartPane = host.querySelector<HTMLElement>(".chart-pane")!;
    const bounds = chartPane.getBoundingClientRect();
    const axisClick = () => new MouseEvent("dblclick", {
      bubbles: true, cancelable: true, clientX: bounds.left + 400, clientY: bounds.bottom - 9,
    });
    await act(async () => {
      chart.current!.setLinkedVisibleTimeRange({ from: rows[200]!.time, to: rows[350]!.time });
    });
    await settle();
    const zoom = chart.current!.getVisibleRange()?.barSpacing;
    assert(zoom, "Missing zoom before editing");
    await act(async () => { color.dispatchEvent(axisClick()); });
    await settle();
    assert(chart.current!.getVisibleRange()?.barSpacing === zoom, "Double-clicking a color reset the time axis");
    await act(async () => { chartPane.dispatchEvent(axisClick()); });
    await until(() => chart.current!.getVisibleRange()?.barSpacing !== zoom, "The actual time axis no longer resets");
    await selectTool("cursor-default");
    for (const next of ["hollow-candlestick", "renko", "candlestick"] as const) {
      chartType = next;
      await act(async () => render());
      await settle();
      await until(() => !!api()?.control?.isReady(), `Drawing did not recover on ${next}`);
    }
    assert(JSON.stringify(saved()) === JSON.stringify(before), "Chart type switch changed existing drawings");
    await selectTool("pen");
    await pointer("pointerdown", 320, 170, 1);
    await pointer("pointermove", 430, 220, 1);
    const ink = host.querySelector<HTMLCanvasElement>('[data-drawing-overlay="live-ink"]');
    assert(ink?.getContext("2d")?.getImageData(0, 0, ink.width, ink.height).data.some(Boolean),
      "No live pen stroke after switching chart types");
    await pointer("pointerup", 430, 220);
    assert(byType("freehand") && saved().length === before.length + 1, "Pen did not commit exactly once");
    // Reproduce a workspace splitter crossing a settings panel, not just a
    // variant menu. The checkbox must receive the pointer at the crossing.
    host.style.height = "800px";
    await act(async () => root.render(<>
      <DrawingToolbar activeTool="fibonacci" penColor="#497df4" penSize={2}
        onClearAll={() => {}} onToggleDrawingsHidden={() => {}} onPositionSizeChange={() => {}} />
      <div className="multi-chart-grid">
        <div className="workspace-split-handle-layer">
          <div className="workspace-split-handle workspace-split-handle-horizontal" />
        </div>
      </div>
    </>));
    const fib = host.querySelector('[data-drawing-tool="fibonacci"]');
    assert(fib, "Missing Fibonacci tool");
    await act(async () => fib.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true, button: 2 })));
    await settle();
    const row = [...host.querySelectorAll(".fib-level-row")].find(item => item.textContent?.trim() === "0.382");
    const checkbox = row?.querySelector(".fib-level-check");
    assert(checkbox, "Missing Fibonacci level");
    const box = checkbox.getBoundingClientRect();
    const x = box.left + box.width / 2;
    const y = box.top + box.height / 2;
    const splitter = host.querySelector<HTMLElement>(".workspace-split-handle")!;
    splitter.style.cssText = `top:${y - splitter.parentElement!.getBoundingClientRect().top - 4}px;width:100%;height:8px`;
    assert(document.elementFromPoint(x, y) === checkbox, "Grid splitter intercepts Fibonacci settings");
    await press("Escape");
    assert(document.elementFromPoint(x, y) === splitter, "Grid splitter not restored after closing the panel");
    return { status: "PASS", saved: before, scope: "Real Chromium pointer creation (arrow, three-click channel, rectangle, plain/arrow paths, callout, price label), vertex edits, channel width drag, callout target drag, price label drag, zone options, text editor zoom, history, interval switch, IndexedDB remount, export and pen after chart type changes" };
  } finally { await act(async () => root.unmount()); host.remove(); }
}
