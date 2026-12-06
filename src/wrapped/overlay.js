import { normalizeProvider } from "../provider-state.js";
import { cardToBlob, captureCardsAsZip, captureCardsAsPdf, downloadBlob, sanitizeExportName } from "../png-export.js";
import { mountWrappedBackground } from "./background.js";
import { WRAPPED_ENABLED, WRAPPED_YEAR } from "./config.js";
import { mountWrappedGlobe } from "./globe.js";
import { drawShareCard, downloadShareCard } from "./share-card.js";
import { buildWrappedSlides, formatCount, formatDecimal, navigateSlide } from "./slides.js";

let activeDialog;

const isLiteLLMPricing = (source) => source === "LiteLLM live" || source === "LiteLLM cached";

export function openWrappedOverlay({ provider = "all", host = "all", remoteVersionsKey = "", timezone = "UTC", onPricingRefreshed } = {}) {
  if (!WRAPPED_ENABLED) return;
  if (activeDialog) {
    if (activeDialog.open) activeDialog.querySelector("[data-wrapped-close]").focus();
    return;
  }

  provider = normalizeProvider(provider);
  let hostScope = typeof host === "string" && /^(all|local|[a-z0-9][a-z0-9_-]{1,63})$/.test(host) ? host : "all";
  let fallbackHost = null;
  const dialog = document.createElement("dialog");
  dialog.className = "ww-dialog";
  dialog.setAttribute("aria-label", `MeterMesh ${WRAPPED_YEAR} Wrapped`);
  dialog.innerHTML = `
    <div class="ww-panel">
      <div class="ww-background" aria-hidden="true"></div>
      <div class="ww-chrome">
        <nav class="ww-progress" aria-label="Story progress" data-export-hide data-export-collapse></nav>
        <div class="ww-topline">
          <span class="ww-chrome-label">MM / WRAPPED</span>
          <div class="ww-export-actions" data-export-hide data-export-collapse>
            <button type="button" data-wrapped-export-png data-export-hide data-export-collapse disabled>Save PNG</button>
            <button type="button" data-wrapped-export-zip data-export-hide data-export-collapse aria-label="Download all slides as ZIP" disabled>ZIP</button>
            <button type="button" data-wrapped-export-pdf data-export-hide data-export-collapse aria-label="Save all slides as PDF" disabled>PDF</button>
          </div>
          <button type="button" class="ww-close" data-wrapped-close data-export-hide data-export-collapse aria-label="Close Wrapped" autofocus>×</button>
          <span class="ww-slide-export-status" role="status" aria-live="polite" data-export-hide data-export-collapse></span>
        </div>
      </div>
      <div class="ww-stage">
        <button type="button" class="ww-zone ww-zone-prev" tabindex="-1" aria-hidden="true" data-wrapped-prev data-export-hide data-export-collapse></button>
        <div class="ww-content"></div>
        <button type="button" class="ww-zone ww-zone-next" tabindex="-1" aria-hidden="true" data-wrapped-next data-export-hide data-export-collapse></button>
      </div>
      <nav class="ww-navigation" aria-label="Story controls" data-export-hide data-export-collapse>
        <button type="button" data-wrapped-prev><span aria-hidden="true">←</span> Prev</button>
        <span class="ww-position"></span>
        <button type="button" data-wrapped-next>Next <span aria-hidden="true">→</span></button>
      </nav>
    </div>`;

  const opener = document.activeElement;
  const previousOverflow = document.body.style.overflow;
  const previousRootOverflow = document.documentElement.style.overflow;
  const motionPreference = window.matchMedia("(prefers-reduced-motion: reduce)");
  let reducedMotion = motionPreference.matches;
  const lifecycle = new AbortController();
  const progress = dialog.querySelector(".ww-progress");
  const content = dialog.querySelector(".ww-content");
  const previous = [...dialog.querySelectorAll("[data-wrapped-prev]")];
  const next = [...dialog.querySelectorAll("[data-wrapped-next]")];
  const position = dialog.querySelector(".ww-position");
  const exportActions = dialog.querySelector(".ww-export-actions");
  const exportMessage = dialog.querySelector(".ww-slide-export-status");
  const payloads = new Map();
  let payload;
  let fetchController;
  let pricingRequest;
  let pricingError;
  let pricingRefreshed = false;
  let globe;
  let slideLifetime;
  let countFrame = 0;
  let finishCount;
  let scope = "all";
  let status = "loading";
  let index = 0;
  let slides = [];
  let background;
  let wrappedExportJob;

  function hasUnexpectedHostFallback(result) {
    if (hostScope === "all") return false;
    const returnedHost = result?.meta?.host;
    return typeof returnedHost === "string" && returnedHost !== hostScope;
  }

  function wrappedHostExportSlug(snapshotPayload) {
    const effectiveHost = snapshotPayload?.meta?.host || hostScope || "all";
    const multiHost = Array.isArray(snapshotPayload?.meta?.hosts) && snapshotPayload.meta.hosts.length > 1;
    return (effectiveHost !== "all" || multiHost) ? `-${sanitizeExportName(effectiveHost)}` : "";
  }

  function wrappedHostHeadingLabel(snapshotPayload) {
    const effectiveHost = snapshotPayload?.meta?.host || hostScope || "all";
    const hosts = Array.isArray(snapshotPayload?.meta?.hosts) ? snapshotPayload.meta.hosts : [];
    const coverage = effectiveHost === "all" && snapshotPayload?.meta?.host_coverage?.partial
      ? snapshotPayload.meta.host_coverage
      : null;
    if (coverage) return `All hosts (${coverage.attached} of ${coverage.total} remote hosts)`;
    if (effectiveHost === "all") return hosts.length > 1 ? "All hosts" : "";
    if (effectiveHost === "local") return "Local";
    const match = hosts.find((item) => item.host_id === effectiveHost);
    return match?.display_name || effectiveHost;
  }

  function syncExportButtons() {
    const unavailable = status !== "ready"
      || !payload?.meta?.has_data
      || Boolean(pricingRequest)
      || hasUnexpectedHostFallback(payload);
    const busy = Boolean(wrappedExportJob);
    for (const button of exportActions.querySelectorAll("button")) {
      button.disabled = unavailable;
      if (busy && !unavailable) {
        button.setAttribute("aria-disabled", "true");
        button.setAttribute("aria-busy", "true");
      } else {
        button.removeAttribute("aria-disabled");
        button.removeAttribute("aria-busy");
      }
    }
  }

  function cancelWrappedExport() {
    if (!wrappedExportJob) return;
    wrappedExportJob.controller.abort();
    wrappedExportJob = null;
    if (dialog.open) exportMessage.textContent = "Export canceled.";
  }

  function clearSlide() {
    slideLifetime?.abort();
    cancelAnimationFrame(countFrame);
    finishCount = null;
    globe?.destroy();
    globe = null;
  }

  function countUp() {
    const targets = [...content.querySelectorAll("[data-wrapped-count]")];
    if (reducedMotion || !targets.length) return;
    const started = performance.now();
    function updateCounts(fraction) {
      for (const element of targets) {
        const value = Number(element.dataset.wrappedCount) * fraction;
        element.textContent = element.dataset.countFormat === "decimal" ? formatDecimal(value) : formatCount(Math.round(value));
      }
    }
    finishCount = () => {
      cancelAnimationFrame(countFrame);
      updateCounts(1);
      finishCount = null;
    };
    function draw(now) {
      const t = Math.max(0, Math.min(1, (now - started) / 780));
      updateCounts(1 - (1 - t) ** 3);
      if (t < 1) countFrame = requestAnimationFrame(draw);
      else finishCount = null;
    }
    draw(started);
  }

  function render({ focusSlide = false, keepScopeFocus = false } = {}) {
    clearSlide();
    syncExportButtons();
    slideLifetime = new AbortController();
    slides = buildWrappedSlides(payload, {
      provider, scope, status, hostScope, fallbackHost, pricingPending: Boolean(pricingRequest), pricingError, pricingRefreshed
    });
    index = navigateSlide(index, 0, slides.length);
    const slide = slides[index];
    background.setPalette(slide.palette);
    progress.innerHTML = slides.map(({ id }, number) => `
      <button type="button" data-wrapped-slide="${number}" aria-label="Slide ${number + 1}: ${id}"
        ${number === index ? 'aria-current="step"' : ""} ${slides.length === 1 ? "disabled" : ""}></button>
    `).join("");
    progress.hidden = slides.length < 2;
    previous.forEach((button) => { button.disabled = index === 0; });
    next.forEach((button) => { button.disabled = index >= slides.length - 1; });
    position.textContent = slides.length > 1
      ? `${String(index + 1).padStart(2, "0")} / ${String(slides.length).padStart(2, "0")}`
      : String(WRAPPED_YEAR);
    content.innerHTML = `<section class="ww-slide ww-slide-${slide.id}">${slide.html}</section>`;
    content.scrollTop = 0;
    const globeCanvas = content.querySelector("[data-wrapped-globe]");
    if (globeCanvas) globe = mountWrappedGlobe(globeCanvas, payload.twin, reducedMotion);
    const poster = content.querySelector("[data-wrapped-poster]");
    if (poster && !drawShareCard(poster, payload.summary)) {
      content.querySelector("[data-wrapped-save]").disabled = true;
      content.querySelector("[data-wrapped-export-status]").textContent = "PNG export is unavailable in this browser.";
    }
    countUp();
    if (keepScopeFocus) content.querySelector(`[data-wrapped-provider="${scope}"]`)?.focus({ preventScroll: true });
    else if (focusSlide) content.querySelector("[data-wrapped-heading]")?.focus({ preventScroll: true });
  }

  function wrappedUrl(providerScope) {
    const query = new URLSearchParams({ year: String(WRAPPED_YEAR), provider: providerScope, timezone });
    if (hostScope !== "all") query.set("host", hostScope);
    return `/api/wrapped?${query}`;
  }

  function cacheKeyFor(providerScope) {
    return `${hostScope}:${remoteVersionsKey}:${providerScope}`;
  }

  function cancelPricingRetry() {
    pricingRequest?.abort();
    pricingRequest = null;
  }

  function renderPricing(focusSelector) {
    const focused = document.activeElement;
    const inPricingActions = focused?.closest(".ww-pricing-actions");
    render();
    if (inPricingActions) content.querySelector(focusSelector)?.focus({ preventScroll: true });
    else if (!focused?.isConnected) content.querySelector("[data-wrapped-heading]")?.focus({ preventScroll: true });
  }

  async function retryPricing() {
    if (pricingRequest) return;
    cancelWrappedExport();
    const request = new AbortController();
    pricingRequest = request;
    pricingError = null;
    renderPricing('[data-action="start"]');
    const isStale = () => pricingRequest !== request || !dialog.open;
    const url = wrappedUrl(scope);
    let failure = "Could not reach LiteLLM.";
    let pricing;
    let result;
    try {
      const response = await fetch("/api/pricing/refresh", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: "{}", cache: "no-store", signal: request.signal
      });
      if (isStale()) return;
      if (!response.ok) throw new Error("Pricing refresh request failed");
      pricing = await response.json();
      if (isStale()) return;
      if (!isLiteLLMPricing(pricing?.source)) {
        const error = pricing?.error;
        if (typeof error === "string" && /^[A-Za-z_][A-Za-z0-9_]{0,39}$/.test(error)) {
          failure = `Could not reach LiteLLM (${error}).`;
        }
        throw new Error("LiteLLM catalog unavailable");
      }

      // A refresh changes pricing for every scope; keep the current cover until
      // its replacement is ready so Continue can still use the fallback story.
      payloads.clear();
      failure = "Could not reload your Wrapped.";
      const wrapped = await fetch(url, { cache: "no-store", signal: request.signal });
      if (isStale()) return;
      if (!wrapped.ok) throw new Error("Wrapped request failed");
      result = await wrapped.json();
      if (isStale()) return;
      if (hasUnexpectedHostFallback(result)) {
        fallbackHost = result.meta.host;
        pricingRequest = null;
        payload = null;
        status = "host_unavailable";
        render({ focusSlide: true });
        return;
      }
      if (!isLiteLLMPricing(result?.meta?.pricing_source)) throw new Error("Updated Wrapped pricing unavailable");
    } catch {
      if (isStale()) return;
      pricingRequest = null;
      pricingError = `${failure} Try again or continue with fallback.`;
      renderPricing('[data-action="retry-pricing"]');
      return;
    }
    pricingRequest = null;
    fallbackHost = null;
    payloads.set(cacheKeyFor(scope), result);
    payload = result;
    pricingRefreshed = pricing.live === true && result.meta.pricing_source === "LiteLLM live";
    renderPricing("[data-wrapped-next]");
    onPricingRefreshed?.();
  }

  async function load(nextScope, focusScope = false) {
    cancelWrappedExport();
    cancelPricingRetry();
    pricingError = "";
    pricingRefreshed = false;
    fallbackHost = null;
    fetchController?.abort();
    scope = nextScope;
    index = 0;
    payload = payloads.get(cacheKeyFor(scope));
    status = payload ? "ready" : "loading";
    render({ keepScopeFocus: focusScope });
    if (payload) return;

    const request = new AbortController();
    fetchController = request;
    const isStale = () => request.signal.aborted || !dialog.open;
    try {
      const response = await fetch(wrappedUrl(scope), { cache: "no-store", signal: request.signal });
      if (isStale()) return;
      if (response.status === 404) {
        status = "disabled";
        render({ focusSlide: content.contains(document.activeElement) });
        return;
      }
      if (!response.ok) throw new Error("Wrapped request failed");
      const result = await response.json();
      if (isStale()) return;
      if (hasUnexpectedHostFallback(result)) {
        fallbackHost = result.meta.host;
        payload = null;
        status = "host_unavailable";
      } else {
        fallbackHost = null;
        payloads.set(cacheKeyFor(scope), result);
        payload = result;
        status = "ready";
      }
    } catch {
      if (isStale()) return;
      status = "error";
    }
    const insideSlide = content.contains(document.activeElement);
    render({
      keepScopeFocus: insideSlide && Boolean(document.activeElement.dataset.wrappedProvider),
      focusSlide: insideSlide
    });
  }

  function show(newIndex) {
    if (newIndex === index) return;
    cancelPricingRetry();
    pricingRefreshed = false;
    index = newIndex;
    render({ focusSlide: true });
  }

  async function save(button) {
    if (status !== "ready" || !payload?.meta?.has_data || hasUnexpectedHostFallback(payload)) return;
    const canvas = content.querySelector("[data-wrapped-poster]");
    const message = content.querySelector("[data-wrapped-export-status]");
    const signal = slideLifetime.signal;
    button.disabled = true;
    try {
      const hostSlug = wrappedHostExportSlug(payload);
      if (await downloadShareCard(canvas, payload.meta.year, signal, hostSlug)) message.textContent = "PNG downloaded.";
    } catch {
      if (!signal.aborted) message.textContent = "Could not save the PNG. Try again.";
    } finally {
      if (!signal.aborted) button.disabled = false;
    }
  }

  function mountExportSlide(slide, snapshotPayload, width, assertCurrent) {
    assertCurrent();
    const host = document.createElement("div");
    host.className = "ww-dialog ww-export-host";
    host.setAttribute("aria-hidden", "true");
    host.inert = true;
    host.innerHTML = `
      <div class="ww-panel ww-export-panel">
        <div class="ww-background" aria-hidden="true"></div>
        <div class="ww-stage"><div class="ww-content">
          <section class="ww-slide ww-slide-${slide.id}">${slide.html}</section>
        </div></div>
      </div>`;
    const element = host.querySelector(".ww-panel");
    element.style.width = `${width}px`;
    element.style.minHeight = `${width * 16 / 9}px`;
    document.body.append(host);
    let exportBackground;
    let exportGlobe;
    function dispose() {
      exportGlobe?.destroy();
      exportBackground?.destroy();
      for (const canvas of host.querySelectorAll("canvas")) {
        canvas.width = 0;
        canvas.height = 0;
      }
      host.remove();
    }
    try {
      const backgroundHost = host.querySelector(".ww-background");
      exportBackground = mountWrappedBackground(backgroundHost, true);
      const globeCanvas = host.querySelector("[data-wrapped-globe]");
      if (globeCanvas) {
        exportGlobe = mountWrappedGlobe(globeCanvas, snapshotPayload.twin, true);
        if (!exportGlobe) throw new Error("Could not draw the Wrapped globe.");
      }
      const poster = host.querySelector("[data-wrapped-poster]");
      if (poster && !drawShareCard(poster, snapshotPayload.summary)) throw new Error("Could not draw the Wrapped poster.");
      function beforeCanvasRead(canvas) {
        if (canvas.parentElement === backgroundHost && !exportBackground.renderStatic(slide.palette)) {
          throw new Error("Could not draw the Wrapped background.");
        }
        if (canvas === globeCanvas) exportGlobe.renderStatic();
      }
      return { element, beforeCanvasRead, dispose };
    } catch (error) {
      dispose();
      throw error;
    }
  }

  async function exportWrapped(format) {
    if (
      status !== "ready"
      || !payload?.meta?.has_data
      || hasUnexpectedHostFallback(payload)
      || pricingRequest
      || wrappedExportJob
      || !dialog.open
    ) return;
    const controller = new AbortController();
    const { signal } = controller;
    const job = { controller };
    const snapshotScope = scope;
    const currentIndex = index;
    const isCurrent = () => wrappedExportJob === job && dialog.open && !signal.aborted;
    function assertCurrent() {
      if (!isCurrent()) throw new DOMException("Wrapped export canceled.", "AbortError");
    }
    const cancelOnClose = () => controller.abort();
    lifecycle.signal.addEventListener("abort", cancelOnClose, { once: true });
    wrappedExportJob = job;
    syncExportButtons();
    const label = format.toUpperCase();
    exportMessage.textContent = `Preparing ${label}…`;
    try {
      const snapshotPayload = structuredClone(payload);
      const snapshotSlides = buildWrappedSlides(snapshotPayload, { provider, scope: snapshotScope, status: "ready" });
      const width = dialog.querySelector(".ww-panel").getBoundingClientRect().width;
      const cards = snapshotSlides.map((slide) => ({
        name: slide.id,
        title: slide.id[0].toUpperCase() + slide.id.slice(1),
        mount: () => mountExportSlide(slide, snapshotPayload, width, assertCurrent)
      }));
      const options = { signal };
      const year = snapshotPayload.meta.year ?? WRAPPED_YEAR;
      const hostSlug = wrappedHostExportSlug(snapshotPayload);
      const base = `metermesh-wrapped-${year}${hostSlug}-${sanitizeExportName(snapshotScope)}`;
      let blob;
      let filename = `${base}.${format}`;
      if (format === "png") {
        const card = cards[currentIndex];
        const { element, beforeCanvasRead, dispose } = card.mount();
        let encoding;
        try {
          encoding = cardToBlob(element, { ...options, beforeCanvasRead });
        } finally {
          dispose();
        }
        blob = await encoding;
        assertCurrent();
        filename = `${base}-${card.name}.png`;
      } else if (format === "zip") {
        blob = await captureCardsAsZip(cards, options);
      } else {
        const hostHeading = wrappedHostHeadingLabel(snapshotPayload);
        const heading = hostHeading
          ? `MeterMesh ${year} Wrapped - ${hostHeading} - ${snapshotPayload.summary.provider_label}`
          : `MeterMesh ${year} Wrapped - ${snapshotPayload.summary.provider_label}`;
        blob = await captureCardsAsPdf(cards, heading, options);
      }
      assertCurrent();
      downloadBlob(blob, filename);
      exportMessage.textContent = `${label} saved.`;
    } catch {
      if (isCurrent()) exportMessage.textContent = `Could not save ${label}. Try again.`;
    } finally {
      lifecycle.signal.removeEventListener("abort", cancelOnClose);
      if (isCurrent()) {
        wrappedExportJob = null;
        syncExportButtons();
      }
    }
  }

  function cleanup() {
    cancelWrappedExport();
    cancelPricingRetry();
    fetchController?.abort();
    clearSlide();
    lifecycle.abort();
    background?.destroy();
    dialog.remove();
    if (activeDialog === dialog) activeDialog = null;
    document.body.style.overflow = previousOverflow;
    document.documentElement.style.overflow = previousRootOverflow;
    const returnFocus = [opener, document.querySelector("#wrapped-trigger"), document.querySelector("#settings-trigger")]
      .find((element) => element?.isConnected && element !== document.body && !element.disabled)
      ?? document.querySelector(".provider-option.active");
    returnFocus?.focus({ preventScroll: true });
  }

  dialog.addEventListener("close", cleanup, { once: true });
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) {
      dialog.close();
      return;
    }
    const button = event.target.closest("button");
    if (!button || button.disabled || button.getAttribute("aria-disabled") === "true") return;
    const { dataset } = button;
    if ("wrappedClose" in dataset) dialog.close();
    if ("wrappedNext" in dataset || dataset.action === "start") show(navigateSlide(index, 1, slides.length));
    if ("wrappedPrev" in dataset) show(navigateSlide(index, -1, slides.length));
    if ("wrappedSlide" in dataset) show(Number(dataset.wrappedSlide));
    if ("wrappedReplay" in dataset) show(0);
    if ("wrappedRetry" in dataset) void load(scope);
    if (dataset.action === "retry-pricing") void retryPricing();
    if (dataset.wrappedSwitchHost) {
      const nextHost = dataset.wrappedSwitchHost;
      if (/^(all|local|[a-z0-9][a-z0-9_-]{1,63})$/.test(nextHost)) {
        hostScope = nextHost;
        fallbackHost = null;
        payloads.clear();
        void load(scope);
      }
    }
    if (dataset.wrappedProvider && dataset.wrappedProvider !== scope) void load(dataset.wrappedProvider, true);
    if ("wrappedSave" in dataset) void save(button);
    if ("wrappedExportPng" in dataset) void exportWrapped("png");
    if ("wrappedExportZip" in dataset) void exportWrapped("zip");
    if ("wrappedExportPdf" in dataset) void exportWrapped("pdf");
  }, { signal: lifecycle.signal });
  dialog.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.key === " " && event.target.closest("button")) return;
    if (!["ArrowRight", "ArrowLeft", " "].includes(event.key)) return;
    event.preventDefault();
    show(navigateSlide(index, event.key === "ArrowLeft" ? -1 : 1, slides.length));
  }, { signal: lifecycle.signal });

  document.body.append(dialog);
  activeDialog = dialog;
  try {
    dialog.showModal();
    document.body.style.overflow = "hidden";
    document.documentElement.style.overflow = "hidden";
    background = mountWrappedBackground(dialog.querySelector(".ww-background"), reducedMotion);
    motionPreference.addEventListener("change", ({ matches }) => {
      if (!dialog.open) return;
      reducedMotion = matches;
      background.setReducedMotion(matches);
      globe?.setReducedMotion(matches);
      if (matches) finishCount?.();
    }, { signal: lifecycle.signal });
    void load(scope);
  } catch (error) {
    // The close event owns teardown once the dialog has entered the top layer.
    if (dialog.open) dialog.close();
    else cleanup();
    throw error;
  }
}
