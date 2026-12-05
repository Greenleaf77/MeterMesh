const encoder = new TextEncoder();
const ZIP_U16 = 0xffff;
const ZIP_U32 = 0xffffffff;
const PDF_MARGIN = 36;
const PDF_TOP_BAND = 28;
const PDF_BOTTOM_BAND = 24;

export const MAX_CANVAS_DIM = 8192;
export const MAX_CANVAS_PIXELS = 16_777_216;

function exportSlug(name) {
  const basename = String(name ?? "").replace(/[/\\]/g, "");
  return basename.includes("..") ? "" : basename.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
}

export function sanitizeExportName(name, fallback = "card") {
  return exportSlug(name) || exportSlug(fallback) || "card";
}

export function uniqueEntryNames(names, extension = ".png") {
  const emitted = new Set();
  return names.map((name) => {
    const base = sanitizeExportName(name);
    let entry = `${base}${extension}`;
    for (let suffix = 2; emitted.has(entry); suffix += 1) {
      entry = `${base}-${suffix}${extension}`;
    }
    emitted.add(entry);
    return entry;
  });
}

const crcTable = Uint32Array.from({ length: 256 }, (_, byte) => {
  let crc = byte;
  for (let bit = 0; bit < 8; bit += 1) crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
  return crc;
});

function crc32(bytes) {
  let crc = ZIP_U32;
  for (const byte of bytes) crc = (crc >>> 8) ^ crcTable[(crc ^ byte) & 0xff];
  return (crc ^ ZIP_U32) >>> 0;
}

export function zipStore(files, now = new Date()) {
  if (!files.length || files.length > ZIP_U16) throw new Error("Invalid entry count for a classic ZIP.");
  let localSize = 0;
  let directorySize = 0;
  const entries = files.map(({ name, bytes }) => {
    const nameBytes = encoder.encode(name);
    const size = bytes.length;
    if (!nameBytes.length || nameBytes.length > ZIP_U16 || !Number.isSafeInteger(size) || size < 0 || size > ZIP_U32) {
      throw new Error("An entry exceeds classic ZIP limits.");
    }
    const localOffset = localSize;
    localSize += 30 + nameBytes.length + size;
    directorySize += 46 + nameBytes.length;
    if (localSize + directorySize > ZIP_U32) throw new Error("Archive exceeds classic ZIP limits.");
    return { nameBytes, bytes, size, localOffset };
  });
  const dosMin = new Date(1980, 0, 1, 0, 0, 0);
  const dosMax = new Date(2107, 11, 31, 23, 59, 58);
  const clamped = Number.isNaN(now.getTime()) ? dosMin
    : now < dosMin ? dosMin
    : now > dosMax ? dosMax
    : now;
  const time = (clamped.getHours() << 11) | (clamped.getMinutes() << 5) | (clamped.getSeconds() >> 1);
  const date = ((clamped.getFullYear() - 1980) << 9) | ((clamped.getMonth() + 1) << 5) | clamped.getDate();
  const archive = new Uint8Array(localSize + directorySize + 22);
  const view = new DataView(archive.buffer);
  let directoryOffset = localSize;

  for (const { nameBytes, bytes, size, localOffset } of entries) {
    const crc = crc32(bytes);
    view.setUint32(localOffset, 0x04034b50, true);
    view.setUint16(localOffset + 4, 20, true);
    view.setUint16(localOffset + 6, 0x0800, true);
    view.setUint16(localOffset + 10, time, true);
    view.setUint16(localOffset + 12, date, true);
    view.setUint32(localOffset + 14, crc, true);
    view.setUint32(localOffset + 18, size, true);
    view.setUint32(localOffset + 22, size, true);
    view.setUint16(localOffset + 26, nameBytes.length, true);
    archive.set(nameBytes, localOffset + 30);
    archive.set(bytes, localOffset + 30 + nameBytes.length);

    view.setUint32(directoryOffset, 0x02014b50, true);
    view.setUint16(directoryOffset + 4, 20, true);
    view.setUint16(directoryOffset + 6, 20, true);
    view.setUint16(directoryOffset + 8, 0x0800, true);
    view.setUint16(directoryOffset + 12, time, true);
    view.setUint16(directoryOffset + 14, date, true);
    view.setUint32(directoryOffset + 16, crc, true);
    view.setUint32(directoryOffset + 20, size, true);
    view.setUint32(directoryOffset + 24, size, true);
    view.setUint16(directoryOffset + 28, nameBytes.length, true);
    view.setUint32(directoryOffset + 42, localOffset, true);
    archive.set(nameBytes, directoryOffset + 46);
    directoryOffset += 46 + nameBytes.length;
  }

  view.setUint32(directoryOffset, 0x06054b50, true);
  view.setUint16(directoryOffset + 8, entries.length, true);
  view.setUint16(directoryOffset + 10, entries.length, true);
  view.setUint32(directoryOffset + 12, directorySize, true);
  view.setUint32(directoryOffset + 16, localSize, true);
  return archive;
}

export function asciiPdfText(text) {
  return String(text ?? "").replace(/[·–—]/g, "-").replace(/×/g, "x").replace(/…/g, "...")
    .replace(/[‘’]/g, "'").replace(/[“”]/g, '"')
    .replace(/[^\x20-\x7e]/gu, "?").replace(/[\\()]/g, "\\$&");
}

export function flattenRgbaToRgb(rgba, bg = [14, 14, 17]) {
  const rgb = new Uint8Array((rgba.length / 4) * 3);
  for (let i = 0, out = 0; i < rgba.length; i += 4, out += 3) {
    const alpha = rgba[i + 3];
    const inverse = 255 - alpha;
    for (let channel = 0; channel < 3; channel += 1) {
      rgb[out + channel] = Math.round((rgba[i + channel] * alpha + bg[channel] * inverse) / 255);
    }
  }
  return rgb;
}

export async function buildPdfDocument(pages, heading = "MeterMesh", { compress = true, signal } = {}) {
  const useDeflate = compress && typeof CompressionStream !== "undefined";
  const chunks = [];
  const offsets = [0];
  const pageIds = [];
  let length = 0;
  function write(chunk) {
    const bytes = typeof chunk === "string" ? encoder.encode(chunk) : chunk;
    chunks.push(bytes);
    length += bytes.length;
  }
  function writeObject(id, body, stream) {
    offsets[id] = length;
    write(`${id} 0 obj\n${body}\n`);
    if (stream) {
      write("stream\n");
      write(stream);
      write("\nendstream\n");
    }
    write("endobj\n");
  }
  const point = (value) => value.toFixed(2);
  const textAt = (size, y, text) => `BT /F1 ${size} Tf ${PDF_MARGIN} ${point(y)} Td (${asciiPdfText(text)}) Tj ET`;

  signal?.throwIfAborted();
  write("%PDF-1.4\n");
  write(Uint8Array.of(37, 226, 227, 207, 211, 10)); // Binary PDF marker.
  writeObject(1, "<< /Type /Catalog /Pages 2 0 R >>");
  writeObject(3, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>");

  // The capture path supplies pages lazily, so only one uncompressed image is needed at a time.
  for await (const { width, height, rgbBytes, title } of pages) {
    signal?.throwIfAborted();
    if (!Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0 ||
        rgbBytes.length !== width * height * 3) throw new Error("Invalid PDF image dimensions.");
    const pageId = 4 + pageIds.length * 3;
    const paintId = pageId + 1;
    const imageId = pageId + 2;
    pageIds.push(pageId);
    const [w, h] = width >= height ? [841.89, 595.28] : [595.28, 841.89];
    const availableWidth = w - 2 * PDF_MARGIN;
    const availableHeight = h - 2 * PDF_MARGIN - PDF_TOP_BAND - PDF_BOTTOM_BAND;
    const scale = Math.min(availableWidth / width, availableHeight / height);
    const drawWidth = width * scale;
    const drawHeight = height * scale;
    const x = (w - drawWidth) / 2;
    const y = PDF_MARGIN + PDF_BOTTOM_BAND + (availableHeight - drawHeight) / 2;
    const paintBytes = encoder.encode([
      textAt(13, h - PDF_MARGIN - 13, heading),
      `q ${point(drawWidth)} 0 0 ${point(drawHeight)} ${point(x)} ${point(y)} cm /Im1 Do Q`,
      textAt(10, PDF_MARGIN + 6, `${title} · ${pageIds.length}`)
    ].join("\n"));
    const imageBytes = useDeflate ? await deflate(rgbBytes, signal) : rgbBytes;
    signal?.throwIfAborted();
    writeObject(pageId, `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${w} ${h}] /Resources << /Font << /F1 3 0 R >> /XObject << /Im1 ${imageId} 0 R >> >> /Contents ${paintId} 0 R >>`);
    writeObject(paintId, `<< /Length ${paintBytes.length} >>`, paintBytes);
    writeObject(imageId, `<< /Type /XObject /Subtype /Image /Width ${width} /Height ${height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Length ${imageBytes.length}${useDeflate ? " /Filter /FlateDecode" : ""} >>`, imageBytes);
  }

  signal?.throwIfAborted();
  if (!pageIds.length) throw new Error("There are no pages to export.");
  writeObject(2, `<< /Type /Pages /Count ${pageIds.length} /Kids [${pageIds.map((id) => `${id} 0 R`).join(" ")}] >>`);
  const xref = length;
  if (xref > 9_999_999_999) throw new Error("PDF exceeds its cross-reference offset limit.");
  write(`xref\n0 ${offsets.length}\n0000000000 65535 f \n`);
  for (const offset of offsets.slice(1)) write(`${String(offset).padStart(10, "0")} 00000 n \n`);
  write(`trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);
  const pdf = new Uint8Array(length);
  let offset = 0;
  for (const bytes of chunks) {
    pdf.set(bytes, offset);
    offset += bytes.length;
  }
  return pdf;
}

async function deflate(bytes, signal) {
  const source = new Blob([bytes]).stream().pipeThrough(new CompressionStream("deflate"), { signal });
  return new Uint8Array(await new Response(source).arrayBuffer());
}

export function captureDimensions(width, height, scale = 2) {
  if (![width, height, scale].every((value) => Number.isFinite(value) && value > 0)) {
    throw new Error("Card has no renderable dimensions.");
  }
  const effectiveScale = Math.min(scale, MAX_CANVAS_DIM / width, MAX_CANVAS_DIM / height,
    Math.sqrt(MAX_CANVAS_PIXELS / (width * height)));
  return {
    width: Math.max(1, Math.floor(width * effectiveScale)),
    height: Math.max(1, Math.floor(height * effectiveScale))
  };
}

const inheritedText = [
  "color", "color-scheme", "direction", "font-family", "font-size", "font-style", "font-weight",
  "font-stretch", "font-variant", "letter-spacing", "line-height", "text-align", "text-transform", "word-spacing"
];
const canvasImageStyles = [
  "position", "inset", "top", "left", "z-index", "display", "border-radius", "object-fit", "opacity"
];

function copyProperties(from, to, properties) {
  for (const name of properties) {
    const value = from.getPropertyValue(name);
    if (value) to.setProperty(name, value);
  }
}

function freezeAnimations(node) {
  node.style.setProperty("animation", "none", "important");
  node.style.setProperty("transition", "none", "important");
}

function imageForCanvas(canvas, beforeCanvasRead) {
  beforeCanvasRead?.(canvas);
  const src = canvas.toDataURL("image/png");
  if (src === "data:,") throw new Error("Could not read a canvas in this card.");
  const img = canvas.ownerDocument.createElement("img");
  const rect = canvas.getBoundingClientRect();
  img.className = canvas.className;
  copyProperties(getComputedStyle(canvas), img.style, canvasImageStyles);
  Object.assign(img.style, { boxSizing: "border-box", width: `${rect.width}px`, height: `${rect.height}px` });
  img.src = src;
  img.alt = "";
  return img;
}

function stylesheetText(sheet, win) {
  let rules;
  try {
    rules = sheet.cssRules;
  } catch (error) {
    if (error.name !== "SecurityError") throw error;
    return ""; // Application styles are same-origin.
  }
  if (!rules || sheet.disabled || (sheet.media?.mediaText && !win.matchMedia(sheet.media.mediaText).matches)) return "";
  function textOf(list) {
    return Array.from(list, (rule) => {
      if (rule.styleSheet) return stylesheetText(rule.styleSheet, win);
      // Keep the live viewport's responsive rules even though the SVG viewport is card-sized.
      if (rule.type === 4) return win.matchMedia(rule.conditionText).matches ? textOf(rule.cssRules) : "";
      return rule.cssText;
    }).join("\n");
  }
  return textOf(rules);
}

function cardMarkup(card, beforeCanvasRead, signal) {
  signal?.throwIfAborted();
  const doc = card.ownerDocument;
  const root = doc.documentElement;
  const rootStyle = getComputedStyle(root);
  const cardStyle = getComputedStyle(card);
  const rect = card.getBoundingClientRect();
  const frame = doc.createElement("div");
  frame.setAttribute("aria-hidden", "true");
  frame.inert = true;
  frame.style.cssText = "position:fixed;left:-100000px;top:0;pointer-events:none;";
  const wrapper = doc.createElement("div");
  wrapper.className = card.closest(".ww-dialog") ? "ww-dialog ww-export-root" : "ww-export-root";
  if (root.dataset.provider) wrapper.dataset.provider = root.dataset.provider;
  wrapper.style.cssText = "position:relative;inset:auto;display:block;height:auto;max-height:none;overflow:visible;";
  copyProperties(rootStyle, wrapper.style, Array.from(rootStyle).filter((name) => name.startsWith("--")));
  copyProperties(cardStyle, wrapper.style, [...inheritedText, ...Array.from(cardStyle).filter((name) => name.startsWith("--"))]);
  const clone = card.cloneNode(true);
  const originals = [card, ...card.querySelectorAll("*")];
  const clones = [clone, ...clone.querySelectorAll("*")];
  const svgIds = [];
  const copies = new Map(originals.map((node, index) => [node, clones[index]]));
  let horizontalOverflow = 0;
  for (let index = 0; index < clones.length; index += 1) {
    const original = originals[index];
    let copy = clones[index];
    if (copy.id && copy.namespaceURI === "http://www.w3.org/2000/svg") svgIds.push([copy, copy.id]);
    copy.removeAttribute("id");
    freezeAnimations(copy);
    const hidden = original.closest("[data-export-hide]");
    if (hidden && card.contains(hidden)) {
      copy.style.setProperty(hidden.hasAttribute("data-export-collapse") ? "display" : "visibility",
        hidden.hasAttribute("data-export-collapse") ? "none" : "hidden", "important");
      continue;
    }
    const overflowX = getComputedStyle(original).overflowX;
    if ((overflowX === "auto" || overflowX === "scroll") && original.scrollWidth > original.clientWidth) {
      horizontalOverflow = Math.max(horizontalOverflow, original.scrollWidth - original.clientWidth);
      for (let node = original; copies.has(node); node = node.parentElement) {
        copies.get(node).style.setProperty("overflow", "visible", "important");
      }
    }
    if (original.localName === "canvas") {
      copy = imageForCanvas(original, beforeCanvasRead);
      clones[index].replaceWith(copy);
      clones[index] = copy;
    }
  }

  const width = Math.ceil(rect.width + horizontalOverflow);
  wrapper.style.width = `${width}px`;
  Object.assign(clone.style, { width: "100%", maxWidth: "none", boxSizing: "border-box", margin: "0" });
  wrapper.append(clone);
  frame.append(wrapper);
  doc.body.append(frame);
  let height;
  try {
    for (const node of clones) {
      const computed = getComputedStyle(node);
      node.style.fontSize = computed.fontSize;
      node.style.lineHeight = computed.lineHeight;
    }
    height = Math.ceil(clone.getBoundingClientRect().height);
  } finally {
    frame.remove();
  }
  // Internal SVG gradients need their IDs back, but only in the detached tree.
  for (const [node, id] of svgIds) node.id = id;
  const markup = new XMLSerializer().serializeToString(wrapper);
  const css = Array.from(doc.styleSheets, (sheet) => stylesheetText(sheet, doc.defaultView)).join("\n").replace(
    /[<&]/g, (char) => char === "<" ? "&lt;" : "&amp;"
  );
  const fontSize = rootStyle.fontSize;
  return { markup, css, fontSize, width, height };
}

function abortable(promise, signal, onAbort) {
  if (!signal) return promise;
  return new Promise((resolve, reject) => {
    function abort() {
      onAbort?.();
      reject(signal.reason);
    }
    signal.addEventListener("abort", abort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
    if (signal.aborted) {
      signal.removeEventListener("abort", abort);
      abort();
    }
  });
}

function releaseCanvas(canvas) {
  canvas.width = 0;
  canvas.height = 0;
}

export async function cardToCanvas(card, { scale = 2, beforeCanvasRead, signal } = {}) {
  const { markup, css, fontSize, width, height } = cardMarkup(card, beforeCanvasRead, signal);
  const dimensions = captureDimensions(width, height, scale);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${dimensions.width}" height="${dimensions.height}" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">
    <style>${css}
      :root { font-size: ${fontSize}; }
      .ww-export-root *, .ww-export-root *::before, .ww-export-root *::after { animation: none !important; transition: none !important; }
    </style>
    <foreignObject width="100%" height="100%">${markup}</foreignObject>
  </svg>`;
  const image = new Image();
  try {
    await abortable(new Promise((resolve, reject) => {
      image.onload = resolve;
      image.onerror = () => reject(new Error("Could not render the card image."));
      image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
    }), signal);
  } finally {
    image.onload = null;
    image.onerror = null;
    if (signal?.aborted) image.removeAttribute("src");
  }
  signal?.throwIfAborted();
  const canvas = card.ownerDocument.createElement("canvas");
  Object.assign(canvas, dimensions);
  try {
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas rendering is unavailable.");
    ctx.drawImage(image, 0, 0, dimensions.width, dimensions.height);
    return canvas;
  } catch (error) {
    releaseCanvas(canvas);
    throw error;
  }
}

export async function cardToBlob(card, options = {}) {
  const { signal } = options;
  const canvas = await cardToCanvas(card, options);
  try {
    signal?.throwIfAborted();
    const blob = await abortable(new Promise((resolve, reject) => {
      canvas.toBlob((png) => png ? resolve(png) : reject(new Error("Could not encode the PNG.")), "image/png");
    }), signal, () => releaseCanvas(canvas));
    signal?.throwIfAborted();
    return blob;
  } finally {
    releaseCanvas(canvas);
  }
}

export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

// Dashboard cards have an existing element. Wrapped supplies a disposable host for each slide.
async function captureCard(card, capture, options) {
  const { signal } = options;
  signal?.throwIfAborted();
  try {
    const staged = card.mount?.();
    let pending;
    try {
      pending = capture(staged?.element ?? card.element, {
        ...options, beforeCanvasRead: staged?.beforeCanvasRead ?? options.beforeCanvasRead
      });
    } finally {
      // Capture reads live layout and canvas pixels before its first await.
      staged?.dispose();
    }
    return await pending;
  } catch (error) {
    signal?.throwIfAborted();
    throw new Error(`Could not capture ${card.title || card.name}.`, { cause: error });
  }
}

export async function captureCardsAsZip(cards, options = {}) {
  const { signal } = options;
  const names = uniqueEntryNames(cards.map(({ name }) => name));
  const files = [];
  for (const [index, card] of cards.entries()) {
    const blob = await captureCard(card, cardToBlob, options);
    signal?.throwIfAborted();
    const bytes = new Uint8Array(await abortable(blob.arrayBuffer(), signal));
    signal?.throwIfAborted();
    files.push({ name: names[index], bytes });
  }
  signal?.throwIfAborted();
  return new Blob([zipStore(files)], { type: "application/zip" });
}

export async function captureCardsAsPdf(cards, heading, options = {}) {
  const { signal } = options;
  async function* pages() {
    for (const card of cards) {
      const canvas = await captureCard(card, cardToCanvas, options);
      let page;
      try {
        signal?.throwIfAborted();
        const { width, height } = canvas;
        const rgba = canvas.getContext("2d").getImageData(0, 0, width, height).data;
        page = { width, height, rgbBytes: flattenRgbaToRgb(rgba), title: card.title };
      } finally {
        releaseCanvas(canvas);
      }
      yield page;
    }
  }
  const pdf = await buildPdfDocument(pages(), heading, options);
  signal?.throwIfAborted();
  return new Blob([pdf], { type: "application/pdf" });
}
