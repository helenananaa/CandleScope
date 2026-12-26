// Run with npm run brand:generate. Commit the outputs so normal web builds need no Electron.
import { app, BrowserWindow } from "electron";
import { writeFileSync } from "node:fs";

const directory = new URL("../public/brand/", import.meta.url);
const write = (name, content) => writeFileSync(new URL(name, directory), content);
const facets = [
  // Path, A0 solid, A6 gradient axis and stops in the 100-unit viewBox.
  ["M48.4 10Q50 7 51.6 10L64 32 43 62 19 58ZM12 71 40 65 77 90H4Q2 90 3 88Z", "#4338FF", [40, 14, 56, 90], ["#843AFF", "#4338FF", "#165AFF"]],
  ["M39 61.4 64 32 77 52 42 62Z", "#23C8FF", [45, 61, 72, 42], ["#0F81FF", "#39EAFF"]],
  ["M45 65 81 58 97 88Q98 91 95 90Z", "#7955FF", [48, 65, 96, 86], ["#5342FF", "#BC56FF"]],
];

function prism(gradient) {
  const paths = facets.map(([d, color], i) =>
    `  <path fill="${gradient ? `url(#facet${i})` : color}" d="${d}"/>`).join("\n");
  if (!gradient) return paths;
  const defs = facets.map(([, , [x1, y1, x2, y2], colors], i) => {
    const stops = colors.map((color, j) =>
      `<stop offset="${j / (colors.length - 1)}" stop-color="${color}"/>`).join("");
    return `    <linearGradient id="facet${i}" gradientUnits="userSpaceOnUse" x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}">${stops}</linearGradient>`;
  });
  return `  <defs>\n${defs.join("\n")}\n  </defs>\n${paths}`;
}

function svg(body, width = 100) {
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} 100">
  <title>CandleScope</title>
${body}
</svg>\n`;
}

function lockup(color) {
  return svg(`${prism(true)}
  <text x="116" y="68" fill="${color}" font-family="IBM Plex Sans, Segoe UI, sans-serif" font-size="54" font-weight="700" letter-spacing="-1.35">CandleScope</text>`, 466);
}

// Rasterize the same vector paths at each target resolution with the bundled Chromium.
async function render(source, size) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  const image = new Image(size, size);
  image.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(source);
  await image.decode();
  canvas.getContext("2d").drawImage(image, 0, 0, size, size);
  return canvas.toDataURL("image/png").split(",")[1];
}

async function generate() {
  const primary = svg(prism(true));
  const compact = svg(prism(false));
  const tile = svg(`  <rect width="100" height="100" rx="23" fill="#fff"/>
  <g transform="translate(8.333 8.333) scale(.83334)">
${prism(true)}
  </g>`);
  const window = new BrowserWindow({ show: false, webPreferences: { sandbox: true } });
  await window.loadURL("about:blank");
  for (const [file, source, size] of [
    ["candlescope-app-icon-1024.png", tile, 1024],
    ["apple-touch-icon.png", tile, 180],
    ["candlescope-window.png", compact, 64],
  ]) {
    const pixels = await window.webContents.executeJavaScript(`(${render})(${JSON.stringify(source)}, ${size})`);
    write(file, Buffer.from(pixels, "base64"));
  }
  write("candlescope-mark.svg", primary);
  write("candlescope-mark-on-dark.svg", primary);
  write("candlescope-mark-compact.svg", compact);
  write("favicon.svg", compact);
  write("candlescope-lockup.svg", lockup("#17181b"));
  write("candlescope-lockup-on-dark.svg", lockup("#ffffff"));
}

app.disableHardwareAcceleration();
app.whenReady().then(generate).then(() => app.quit(), (error) => {
  console.error(error);
  app.exit(1);
});
