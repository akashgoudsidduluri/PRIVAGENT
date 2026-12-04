// Phase 2 item 2.20 (S7-5): observation chart — price-over-time
// with title-change markers, rendered from the 2.11 history
// endpoint data (GET /api/scheduled/{id}/runs).
//
// Pure module: no DOM, no fetch, no imports — the caller fetches
// the runs and injects the returned SVG. It reads ONLY the runs
// array (oldest first, baseline = runs[0]); never job.last_outcome,
// never a single stored state, never the events feed.
//
// - Price-over-time: a polyline + dots for runs with a non-null
//   price. One priced run renders one dot; equal min/max renders a
//   flat line at mid-height (never a divide-by-zero).
// - Title-change markers: a vertical tick at any run whose
//   page_title differs from the previous run's (including
//   null -> title and title -> null), or — when neither run
//   recorded a title — whose text_hash differs. The baseline run
//   itself never gets a marker (it has no previous run).
// - Nothing to draw (no priced run and no marker) returns null
//   and the caller shows a note instead.

export interface ObservationRunLike {
  run_at?: unknown;
  price?: unknown;
  page_title?: unknown;
  text_hash?: unknown;
}

const W = 320;
const H = 96;
const PAD_X = 8;
const PAD_TOP = 12;
const PAD_BOTTOM = 20;

function esc(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function num(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function str(v: unknown): string | null {
  return typeof v === "string" && v !== "" ? v : null;
}

function inr(v: number): string {
  return `₹${Math.round(v).toLocaleString("en-IN")}`;
}

export interface ChartMarker {
  /** run_at epoch seconds of the run that changed. */
  x: number;
  /** New title, or a fallback label when no title was recorded. */
  label: string;
}

/** Title-change markers for a runs series (oldest first). */
export function titleChangeMarkers(runs: readonly ObservationRunLike[]): ChartMarker[] {
  const markers: ChartMarker[] = [];
  for (let i = 1; i < runs.length; i++) {
    const prev = runs[i - 1];
    const cur = runs[i];
    const t = num(cur.run_at);
    if (t === null) continue;
    const prevTitle = str(prev.page_title);
    const curTitle = str(cur.page_title);
    if (curTitle !== prevTitle && (curTitle !== null || prevTitle !== null)) {
      markers.push({ x: t, label: curTitle ?? "Title removed" });
    } else if (curTitle === null && prevTitle === null) {
      const prevHash = str(prev.text_hash);
      const curHash = str(cur.text_hash);
      if (prevHash !== null && curHash !== null && prevHash !== curHash) {
        markers.push({ x: t, label: "Content changed" });
      }
    }
  }
  return markers;
}

/** Human summary of a series, for the aria-label and the caption. */
export function chartSummary(runs: unknown[]): string {
  const rows = (Array.isArray(runs) ? runs : []).filter(
    (r): r is ObservationRunLike => !!r && typeof r === "object",
  );
  const prices = rows.map((r) => num(r.price)).filter((p): p is number => p !== null);
  const markers = titleChangeMarkers(rows);
  const parts = [`${rows.length} run${rows.length === 1 ? "" : "s"}`];
  if (prices.length > 0) {
    parts.push(prices.length === 1
      ? `price ${inr(prices[0])}`
      : `price ${inr(prices[0])} → ${inr(prices[prices.length - 1])}`);
  }
  if (markers.length > 0) {
    parts.push(`${markers.length} title change${markers.length === 1 ? "" : "s"}`);
  }
  return parts.join(" · ");
}

export function buildObservationChart(runs: unknown[]): string | null {
  const rows = (Array.isArray(runs) ? runs : []).filter(
    (r): r is ObservationRunLike => !!r && typeof r === "object",
  );
  if (rows.length === 0) return null;
  const priced = rows
    .map((r, i) => ({ t: num(r.run_at), price: num(r.price), i }))
    .filter((p): p is { t: number; price: number; i: number } => p.t !== null && p.price !== null);
  const markers = titleChangeMarkers(rows);
  if (priced.length === 0 && markers.length === 0) return null;

  const times = rows.map((r) => num(r.run_at)).filter((t): t is number => t !== null);
  const tMin = times.length ? Math.min(...times) : 0;
  const tMax = times.length ? Math.max(...times) : 0;
  const x = (t: number): number =>
    tMax === tMin ? W / 2 : PAD_X + ((t - tMin) / (tMax - tMin)) * (W - PAD_X * 2);
  const prices = priced.map((p) => p.price);
  const pMin = Math.min(...prices);
  const pMax = Math.max(...prices);
  const y = (p: number): number =>
    pMax === pMin ? H / 2 : PAD_TOP + (1 - (p - pMin) / (pMax - pMin)) * (H - PAD_TOP - PAD_BOTTOM);

  const parts: string[] = [];
  parts.push(
    `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Observation history: ${esc(chartSummary(rows))}" ` +
      `preserveAspectRatio="none" style="display:block">`,
  );
  // Title-change markers (behind the line).
  for (const m of markers) {
    const mx = x(m.x).toFixed(1);
    parts.push(
      `<line x1="${mx}" y1="4" x2="${mx}" y2="${H - PAD_BOTTOM + 6}" stroke="#9a5b13" stroke-width="1" stroke-dasharray="3 2">` +
        `<title>Title changed: ${esc(m.label)}</title></line>`,
    );
    parts.push(
      `<circle cx="${mx}" cy="8" r="3" fill="#9a5b13"><title>Title changed: ${esc(m.label)}</title></circle>`,
    );
  }
  // Price line + dots. The first priced run is the baseline dot.
  if (priced.length > 1) {
    const pts = priced.map((p) => `${x(p.t).toFixed(1)},${y(p.price).toFixed(1)}`).join(" ");
    parts.push(`<polyline points="${pts}" fill="none" stroke="#484830" stroke-width="2" />`);
  }
  priced.forEach((p, idx) => {
    const isBaseline = idx === 0;
    parts.push(
      `<circle cx="${x(p.t).toFixed(1)}" cy="${y(p.price).toFixed(1)}" r="${isBaseline ? 4 : 3}" ` +
        `fill="${isBaseline ? "#484830" : "#ffffff"}" ` +
        `stroke="#484830" stroke-width="2">` +
        `<title>${isBaseline ? "Baseline" : "Check"}: ${esc(inr(p.price))}</title></circle>`,
    );
  });
  // Axis labels: earliest / latest run dates.
  if (times.length > 0) {
    const fmt = (t: number): string => new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
    parts.push(`<text x="${PAD_X}" y="${H - 6}" font-size="9" fill="#57554e">${esc(fmt(tMin))}</text>`);
    if (tMax !== tMin) {
      parts.push(`<text x="${W - PAD_X}" y="${H - 6}" font-size="9" text-anchor="end" fill="#57554e">${esc(fmt(tMax))}</text>`);
    }
  }
  parts.push("</svg>");
  return parts.join("");
}
