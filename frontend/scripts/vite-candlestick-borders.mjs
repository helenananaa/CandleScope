import { createHash } from "node:crypto";

// The public series API cannot combine just the four inner-border fills.
// Limit the transform to the tested 5.1.0 ESM files. On dependency upgrades
// recheck the two render passes and the pixel comparisons before opting in.
const supported = {
  development: "887eb4645fc3fd785614ec2389106aa881a74be84f4fa763488ce39d5d1ccb3e",
  production: "924628e420c786a98b7a31dd27d2aa1fd9b4c38678b40536267221e714f3486f",
};

// Vite may append a cache version to excluded dependencies in development.
// Do not intercept raw, URL or worker imports of the same file.
const modulePath = /[/\\]lightweight-charts[/\\]dist[/\\]lightweight-charts\.(development|production)\.mjs(?:\?v=[\w-]+)?$/;

// Both builds use the Candlestick style resolver. Map the private fields
// returned by it back to public options without relying on minified names.
function candleColors(resolver) {
  const fields = {};
  const result = resolver.get("body.body").find(path => path.isReturnStatement());
  for (const { key, value } of result?.node.argument?.properties ?? []) {
    const name = value.right?.consequent?.name;
    const option = name && resolver.scope.getBinding(name)?.path.node.init?.property?.name;
    if (option) fields[option] = key;
  }
  return fields;
}

function borderCall(program) {
  // The inner-border helper has six parameters and makes four fillRect
  // calls. Use its binding so a shadowed identifier cannot match.
  for (const fn of program.get("body")) {
    if (!fn.isFunctionDeclaration() || fn.node.params.length !== 6) continue;
    let fills = 0;
    fn.traverse({
      CallExpression({ node }) {
        if (node.callee.property?.name === "fillRect") fills++;
      },
    });
    if (fills !== 4) continue;
    const refs = program.scope.getBinding(fn.node.id.name).referencePaths;
    if (refs.length === 1 && refs[0].key === "callee") return refs[0].parentPath;
  }
}

function installBorderDraw(program, t) {
  const call = borderCall(program);
  const loop = call?.findParent(path => path.isForStatement());
  if (!loop || call.node.arguments.length !== 6) return false;

  let fields;
  program.traverse({
    ObjectProperty(path) {
      if (path.node.key.name === "Candlestick" && path.get("value").isArrowFunctionExpression()) {
        fields = candleColors(path.get("value"));
      }
    },
  });
  if (!fields?.upColor || !fields.borderUpColor) return false;

  const [ctx] = call.node.arguments;
  let bar;
  loop.traverse({
    AssignmentExpression({ node: { left, right } }) {
      if (left.object?.name === ctx.name && left.property?.name === "fillStyle"
        && right.property?.name === fields.borderUpColor.name) bar = right.object;
    },
  });
  if (!t.isIdentifier(bar)) return false;

  const canMerge = program.scope.generateUidIdentifier("canMergeCandleBorders");
  const draw = program.scope.generateUidIdentifier("drawCandleBorder");
  const ready = loop.scope.generateUidIdentifier("mergeBorders");
  const imports = t.importDeclaration([
    t.importSpecifier(canMerge, t.identifier("canMergeCandleBorders")),
    t.importSpecifier(draw, t.identifier("drawCandleBorder")),
  ], t.stringLiteral("/src/chart-adapter/candlestickBorder.ts"));
  t.addComment(imports, "leading", "! CandleScope modification: combine eligible solid candle border fills. ");
  program.unshiftContainer("body", imports);
  loop.insertBefore(t.variableDeclaration("const", [
    t.variableDeclarator(ready, t.callExpression(canMerge, [ctx])),
  ]));
  call.replaceWith(t.callExpression(draw, [
    ...call.node.arguments, ready,
    t.memberExpression(bar, fields.upColor),
    t.memberExpression(bar, fields.borderUpColor),
    call.node.callee,
  ]));
  return true;
}

export function candlestickBordersPlugin() {
  const modified = new Set();
  return {
    name: "candlescope:candlestick-borders",
    enforce: "pre",
    // Prebundling would bypass the development module transform.
    config: () => ({ optimizeDeps: { exclude: ["lightweight-charts"] } }),
    // Vite drops ordinary banners during minification. Append the notice
    // after minification so the generated line mappings stay unchanged.
    renderChunk: {
      order: "post",
      handler(code, chunk) {
        if (!chunk.moduleIds.some(id => modified.has(id))) return null;
        const notice = "/*! TradingView Lightweight Charts™ v5.1.0 © 2025 TradingView, Inc. https://www.tradingview.com/ " +
          "Apache-2.0 https://www.apache.org/licenses/LICENSE-2.0 — solid candle border fills modified by CandleScope. */";
        return { code: code + "\n" + notice, map: null };
      },
    },
    async transform(code, id) {
      const match = modulePath.exec(id);
      if (!match) return null;
      modified.delete(id);
      const variant = match[1];
      const digest = createHash("sha256").update(code.replaceAll("\r\n", "\n")).digest("hex");
      if (digest === supported[variant]) {
        const { transformAsync } = await import("@babel/core");
        let installed = false;
        const result = await transformAsync(code, {
          filename: id.split("?", 1)[0], sourceMaps: true, configFile: false, babelrc: false,
          compact: variant === "production",
          plugins: [({ types }) => ({
            visitor: { Program(path) { installed = installBorderDraw(path, types); } },
          })],
        });
        if (installed) {
          modified.add(id);
          return { code: result.code, map: result.map };
        }
      }
      this.warn("Unrecognized lightweight-charts renderer. Keeping original candlestick borders.");
      return null;
    },
  };
}
