import { compactNumber } from "../format.js";
import { formatCount, formatDecimal, formatMoney, formatStoryDate } from "./slides.js";

export const POSTER_WIDTH = 1080;
export const POSTER_HEIGHT = 1920;
const displayFont = 'system-ui, "Helvetica Neue", sans-serif';
const dataFont = 'ui-monospace, "SFMono-Regular", monospace';

function label(ctx, text, x, y) {
  ctx.font = `650 24px ${dataFont}`;
  ctx.fillStyle = "#d6d4e4";
  ctx.fillText(text, x, y);
}

function fitText(ctx, text, x, y, width, size, weight = 750, font = displayFont) {
  if (width <= 0) return;
  let fitted = size;
  ctx.font = `${weight} ${fitted}px ${font}`;
  const measured = ctx.measureText(text).width;
  if (measured > width) {
    fitted = Math.max(24, Math.floor(fitted * width / measured));
    ctx.font = `${weight} ${fitted}px ${font}`;
  }
  if (ctx.measureText(text).width > width) {
    if (ctx.measureText("…").width > width) return;
    const characters = Array.from(text);
    let low = 0;
    let high = characters.length - 1;
    while (low < high) {
      const mid = Math.ceil((low + high) / 2);
      const prefix = characters.slice(0, mid).join("");
      if (ctx.measureText(`${prefix}…`).width <= width) low = mid;
      else high = mid - 1;
    }
    text = `${characters.slice(0, low).join("")}…`;
  }
  ctx.fillText(text, x, y);
}

export function drawShareCard(canvas, data) {
  canvas.width = POSTER_WIDTH;
  canvas.height = POSTER_HEIGHT;
  const ctx = canvas.getContext("2d");
  if (!ctx) return false;

  ctx.fillStyle = "#1b1b1b";
  ctx.fillRect(0, 0, POSTER_WIDTH, POSTER_HEIGHT);
  for (const [x, y, radius, bright, blend] of [
    [904, 250, 700, "#3926a1", "#291f59"],
    [102, 1610, 780, "#173b34", "#203028"],
    [1030, 1900, 520, "#704335", "#3f233d"]
  ]) {
    const gradient = ctx.createRadialGradient(x, y, 0, x, y, radius);
    gradient.addColorStop(0, bright);
    gradient.addColorStop(0.46, blend);
    gradient.addColorStop(1, "#1b1b1b00");
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, POSTER_WIDTH, POSTER_HEIGHT);
  }
  for (let ring = 0; ring < 11; ring += 1) {
    ctx.strokeStyle = ring % 3 === 0 ? "#d6ffa04a" : "#aea3ff50";
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.ellipse(880, 261, 91 + ring * 29, 112 + ring * 19, -0.47, 0, Math.PI * 2);
    ctx.stroke();
  }

  const margin = 86;
  const right = POSTER_WIDTH - margin;
  label(ctx, "MM / YEAR IN REVIEW", margin, 105);
  ctx.fillStyle = "#dbffa5";
  fitText(ctx, String(data.year), margin - 10, 350, 890, 232, 890);
  ctx.fillStyle = "#faf9ff";
  fitText(ctx, String(data.provider_label), margin, 447, 900, 70);
  label(ctx, "YOUR YEAR WITH AI", margin, 501);
  function line(y) {
    ctx.fillStyle = "#eeebff44";
    ctx.fillRect(margin, y, right - margin, 2);
  }
  line(558);
  function metric(text, value, x, y, width = 420) {
    label(ctx, text, x, y);
    ctx.fillStyle = "#faf9ff";
    fitText(ctx, value, x, y + 69, width, 65);
  }
  metric("REQUESTS", formatCount(data.total_requests), margin, 628);
  metric("SESSIONS", formatCount(data.total_sessions), 565, 628);
  metric("ACTIVE HOURS", formatDecimal(data.active_hours), margin, 797);
  metric("TOKENS WITH CACHE", compactNumber(data.total_with_cached_tokens), 565, 797);
  line(930);

  label(ctx, "TOP MODELS", margin, 998);
  data.top_models.slice(0, 3).forEach((model, index) => {
    const y = 1081 + index * 100;
    ctx.font = `700 26px ${dataFont}`;
    ctx.fillStyle = "#dbffa5";
    ctx.fillText(`0${index + 1}`, margin, y);
    const tokens = compactNumber(model.total_with_cached_tokens);
    const nameX = margin + 67;
    const gap = 32;
    ctx.textAlign = "right";
    ctx.fillStyle = "#d6d4e4";
    ctx.font = `650 29px ${dataFont}`;
    const tokenWidth = ctx.measureText(tokens).width;
    ctx.fillText(tokens, right, y);
    ctx.textAlign = "left";
    ctx.fillStyle = "#faf9ff";
    fitText(ctx, model.model, nameX, y, right - nameX - tokenWidth - gap, 43);
    line(y + 31);
  });

  metric("PEAK DAY", formatStoryDate(data.peak_day), margin, 1407);
  metric("LONGEST STREAK", `${formatCount(data.longest_streak_days)} days`, 565, 1407);
  metric("ACTIVE DAYS", formatCount(data.active_days), margin, 1573);
  const costAvailable = data.cost_available !== false && data.priced_requests !== 0;
  metric("EST. API VALUE", costAvailable ? formatMoney(data.total_cost_usd) : "N/A", 565, 1573);
  line(1707);
  ctx.fillStyle = "#dbffa5";
  fitText(ctx, `MeterMesh ${data.year} Wrapped`, margin, 1804, 900, 51);
  label(ctx, "BUILT FROM YOUR LOCAL USAGE INDEX", margin, 1856);
  return true;
}

export function downloadShareCard(canvas, year, signal, hostSlug = "") {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (signal.aborted) {
        resolve(false);
        return;
      }
      if (!blob) {
        reject(new Error("Could not render PNG"));
        return;
      }
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `metermesh-wrapped-${year}${hostSlug}.png`;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      resolve(true);
    }, "image/png");
  });
}
