import { t } from "../../i18n/index.js";
import { freezePageCapture } from "./freezePageCapture.js";

const SVG = "http://www.w3.org/2000/svg";

/** An SVG image cannot load external resources. Keep the existing DOM capture
 * for unreadable stylesheets and hosts that require resource embedding. */
function pageStyles(): string | null {
  const rules: string[] = [];
  try {
    for (const sheet of [...document.styleSheets, ...document.adoptedStyleSheets]) {
      if (sheet.disabled || (sheet.media.mediaText && !window.matchMedia(sheet.media.mediaText).matches)) continue;
      for (const rule of Array.from(sheet.cssRules)) {
        if (rule.type === CSSRule.FONT_FACE_RULE) continue;
        const text = rule.cssText;
        if (rule.type === CSSRule.IMPORT_RULE || /url\((?!["']?(?:data:|#))/i.test(text)) return null;
        rules.push(text);
      }
    }
  } catch {
    // Cross-origin stylesheets deny CSSOM access.
    return null;
  }
  return rules.length ? rules.join("\n") : null;
}

/** Freeze the page in the current turn. Let the browser apply the stylesheet
 * once instead of expanding hundreds of computed properties on every node. */
export function freezePageSvg(
  source: HTMLElement,
  include: (element: HTMLElement) => boolean,
  width: number,
  height: number,
  scale: number,
): SVGSVGElement | null {
  if (!source.classList.contains("app-layout") || source.querySelector("iframe, video, picture")) return null;
  const css = pageStyles();
  if (!css) return null;
  const root = freezePageCapture(source, include, "stylesheet");
  root.style.width = `${width}px`;
  root.style.height = `${height}px`;
  const images = Array.from(source.querySelectorAll("img")).filter(include);
  for (const [index, image] of Array.from(root.querySelectorAll("img")).entries()) {
    const original = images[index];
    if (!original || !original.complete || !original.naturalWidth) return null;
    if (image.src.startsWith("data:") && !image.srcset) continue;
    const bitmap = document.createElement("canvas");
    bitmap.width = Math.max(1, Math.ceil(original.width * scale));
    bitmap.height = Math.max(1, Math.ceil(original.height * scale));
    const ctx = bitmap.getContext("2d");
    if (!ctx) return null;
    image.removeAttribute("srcset");
    image.width = original.width;
    image.height = original.height;
    try {
      ctx.drawImage(original, 0, 0, bitmap.width, bitmap.height);
      image.src = bitmap.toDataURL();
    } catch {
      // An image from a different origin can taint this scratch canvas.
      return null;
    }
  }

  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  const style = document.createElementNS(SVG, "style");
  style.textContent = css;
  const container = document.createElementNS(SVG, "foreignObject");
  container.setAttribute("width", "100%");
  container.setAttribute("height", "100%");
  // Keep the theme, locale, CSS variables and ancestor selectors, without
  // copying siblings such as the export dialog or any other portal.
  let content = root;
  for (let parent = source.parentElement; parent; parent = parent.parentElement) {
    const wrapper = parent.cloneNode(false) as HTMLElement;
    if (parent === document.body) wrapper.style.backgroundColor = "transparent";
    wrapper.appendChild(content);
    content = wrapper;
  }
  container.appendChild(content);
  svg.append(style, container);
  return svg;
}

export async function rasterizePageSvg(
  svg: SVGSVGElement,
  scale: number,
  background: string | undefined,
): Promise<HTMLCanvasElement> {
  for (const canvas of Array.from(svg.querySelectorAll("canvas"))) {
    if (!canvas.width || !canvas.height) continue;
    const image = new Image();
    for (const attr of Array.from(canvas.attributes)) image.setAttribute(attr.name, attr.value);
    image.src = canvas.toDataURL();
    canvas.replaceWith(image);
  }
  const image = new Image();
  const markup = new XMLSerializer().serializeToString(svg);
  image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(markup)}`;
  await image.decode();
  const canvas = document.createElement("canvas");
  canvas.width = image.naturalWidth * scale;
  canvas.height = image.naturalHeight * scale;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error(t("export.canvasFailed"));
  if (background) {
    ctx.fillStyle = background;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }
  ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
  return canvas;
}
