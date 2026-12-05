import { normalizeProvider } from "../provider-state.js";
import { mountWrappedBackground } from "./background.js";
import { WRAPPED_ENABLED, WRAPPED_YEAR } from "./config.js";
import { mountWrappedGlobe } from "./globe.js";
import { drawShareCard, downloadShareCard } from "./share-card.js";
import { buildWrappedSlides, formatCount, formatDecimal, navigateSlide } from "./slides.js";

let activeDialog;

const isLiteLLMPricing = (source) => source === "LiteLLM live" || source === "LiteLLM cached";

export function openWrappedOverlay({ provider = "all", timezone = "UTC", onPricingRefreshed } = {}) {
  if (!WRAPPED_ENABLED) return;
  if (activeDialog) {
    if (activeDialog.open) activeDialog.querySelector("[data-wrapped-close]").focus();
    return;
  }

  provider = normalizeProvider(provider);
  const dialog = document.createElement("dialog");
  dialog.className = "ww-dialog";
  dialog.setAttribute("aria-label", `MeterMesh ${WRAPPED_YEAR} Wrapped`);
  dialog.innerHTML = `
    <div class="ww-panel">
      <div class="ww-background" aria-hidden="true"></div>
      <div class="ww-chrome">
        <nav class="ww-progress" aria-label="Story progress"></nav>
        <div class="ww-topline">
          <span class="ww-chrome-label">MM / WRAPPED</span>
          <button type="button" class="ww-close" data-wrapped-close aria-label="Close Wrapped" autofocus>×</button>
        </div>
      </div>
      <div class="ww-stage">
        <button type="button" class="ww-zone ww-zone-prev" tabindex="-1" aria-hidden="true" data-wrapped-prev></button>
        <div class="ww-content"></div>
        <button type="button" class="ww-zone ww-zone-next" tabindex="-1" aria-hidden="true" data-wrapped-next></button>
      </div>
      <nav class="ww-navigation" aria-label="Story controls">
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
    slideLifetime = new AbortController();
    slides = buildWrappedSlides(payload, {
      provider, scope, status, pricingPending: Boolean(pricingRequest), pricingError, pricingRefreshed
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
    return `/api/wrapped?${query}`;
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
      if (!isLiteLLMPricing(result?.meta?.pricing_source)) throw new Error("Updated Wrapped pricing unavailable");
    } catch {
      if (isStale()) return;
      pricingRequest = null;
      pricingError = `${failure} Try again or continue with fallback.`;
      renderPricing('[data-action="retry-pricing"]');
      return;
    }
    pricingRequest = null;
    payloads.set(scope, result);
    payload = result;
    pricingRefreshed = pricing.live === true && result.meta.pricing_source === "LiteLLM live";
    renderPricing("[data-wrapped-next]");
    onPricingRefreshed?.();
  }

  async function load(nextScope, focusScope = false) {
    cancelPricingRetry();
    pricingError = "";
    pricingRefreshed = false;
    fetchController?.abort();
    scope = nextScope;
    index = 0;
    payload = payloads.get(scope);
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
      payloads.set(scope, result);
      payload = result;
      status = "ready";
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
    const canvas = content.querySelector("[data-wrapped-poster]");
    const message = content.querySelector("[data-wrapped-export-status]");
    const signal = slideLifetime.signal;
    button.disabled = true;
    try {
      if (await downloadShareCard(canvas, payload.meta.year, signal)) message.textContent = "PNG downloaded.";
    } catch {
      if (!signal.aborted) message.textContent = "Could not save the PNG. Try again.";
    } finally {
      if (!signal.aborted) button.disabled = false;
    }
  }

  function cleanup() {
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
    if (!button || button.disabled) return;
    const { dataset } = button;
    if ("wrappedClose" in dataset) dialog.close();
    if ("wrappedNext" in dataset || dataset.action === "start") show(navigateSlide(index, 1, slides.length));
    if ("wrappedPrev" in dataset) show(navigateSlide(index, -1, slides.length));
    if ("wrappedSlide" in dataset) show(Number(dataset.wrappedSlide));
    if ("wrappedReplay" in dataset) show(0);
    if ("wrappedRetry" in dataset) void load(scope);
    if (dataset.action === "retry-pricing") void retryPricing();
    if (dataset.wrappedProvider && dataset.wrappedProvider !== scope) void load(dataset.wrappedProvider, true);
    if ("wrappedSave" in dataset) void save(button);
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
