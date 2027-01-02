import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseSync, traverse } from "@babel/core";
import { candlestickBordersPlugin } from "./vite-candlestick-borders.mjs";

const dist = dirname(fileURLToPath(import.meta.resolve("lightweight-charts")));

for (const variant of ["development", "production"]) {
  test(`wire one candle border pass in the installed ${variant} chart library`, async () => {
    const plugin = candlestickBordersPlugin();
    const id = join(dist, `lightweight-charts.${variant}.mjs`);
    const source = readFileSync(id, "utf8");
    const result = await plugin.transform.call({ warn: assert.fail }, source, id);
    assert.ok(result?.map);
    assert.match(plugin.renderChunk.handler("", { moduleIds: [id] }).code, /TradingView.*modified by CandleScope/);
    const ast = parseSync(result.code, { configFile: false, babelrc: false });
    const imported = ast.program.body.find(node => node.source?.value === "/src/chart-adapter/candlestickBorder.ts");
    const [state, draw] = imported.specifiers.map(s => s.local.name);
    const calls = [];
    traverse(ast, {
      CallExpression(path) {
        if ([state, draw].includes(path.node.callee.name)) calls.push(path);
      },
    });
    assert.equal(calls.length, 2);
    const [check, paint] = calls;
    assert.equal(check.node.callee.name, state);
    assert.equal(paint.node.callee.name, draw);
    assert.equal(paint.node.arguments[0].name, check.node.arguments[0].name);
    assert.equal(paint.node.arguments[6].name, check.parent.id.name);
    assert.equal(check.findParent(p => p.isForStatement()), null);
    assert.ok(paint.findParent(p => p.isForStatement()));
    const [, , , , , , , body, border, original] = paint.node.arguments;
    assert.equal(body.object.name, border.object.name);
    assert.notEqual(body.property.name, border.property.name);
    assert.equal(paint.scope.getBinding(original.name).path.node.params.length, 6);
    if (variant === "development") {
      assert.equal(body.property.name, "_internal_barColor");
      assert.equal(border.property.name, "_internal_barBorderColor");
      assert.equal(original.name, "fillRectInnerBorder");
    }
  });
}

test("recognize the development server cache version without altering other import modes", async () => {
  const plugin = candlestickBordersPlugin();
  const id = join(dist, "lightweight-charts.development.mjs");
  const source = readFileSync(id, "utf8");
  const transform = suffix => plugin.transform.call({ warn: assert.fail }, source, id + suffix);
  const result = await transform("?v=cd9f10bf");
  assert.match(result.code, /\/src\/chart-adapter\/candlestickBorder\.ts/);
  for (const suffix of ["?raw", "?url", "?worker", "?v=1234&raw"]) {
    assert.equal(await transform(suffix), null);
  }
});

test("leave unrelated modules and unverified chart builds untouched", async () => {
  const plugin = candlestickBordersPlugin();
  const warnings = [];
  const context = { warn: message => warnings.push(message) };
  const id = join(dist, "lightweight-charts.production.mjs");
  const source = readFileSync(id, "utf8");
  assert.equal(await plugin.transform.call(context, source, "/src/other.mjs"), null);
  assert.equal(warnings.length, 0);
  assert.equal(await plugin.transform.call(context, source + "/* changed */", id), null);
  assert.match(warnings[0], /Keeping original/);
  assert.equal(plugin.renderChunk.handler("", { moduleIds: [id] }), null);
});
