/**
 * Pure-SVG charts for Sofia Transfer Pulse:
 * 1. Real Before/After Transfer Synchronization Timeline
 * 2. Real Joint-Corridor Clumping vs. Staggered Rhythm Strip
 * 3. Paired Wait-Time & Tail-Risk Comparison Bars
 */

import { fmtSecToHHMM, waitStatusColor } from "./i18n.js";

function modeStroke(label, mode) {
  const u = String(label || "").toUpperCase();
  if (u.includes("M1")) return "#C83E37";
  if (u.includes("M2")) return "#1F64B4";
  if (u.includes("M3")) return "#1E8750";
  if (u.includes("M4")) return "#D99B16";
  const m = String(mode || "").toLowerCase();
  if (m.includes("tram") || u.startsWith("TRAM")) return "#C96A1B";
  if (m.includes("trolley") || u.startsWith("TROLLEY")) return "#1E7A8C";
  return "#2F5D8A";
}

function escapeXml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/**
 * Renders a 60-minute peak slice of real incoming arrivals, walking buffer,
 * and outgoing departures for either 'baseline' or 'optimized' scenario.
 */
export function renderTransferTimeline(svgEl, transfer, scenario = "baseline", lang = "en") {
  const inc = scenario === "optimized" ? transfer.optimized_incoming_s : transfer.baseline_incoming_s;
  const out = scenario === "optimized" ? transfer.optimized_outgoing_s : transfer.baseline_outgoing_s;
  const walk = transfer.effective_walk_time_s || 90;

  if (!inc || !inc.length || !out || !out.length) {
    svgEl.innerHTML = `<text x="20" y="40" fill="#7A828E" font-size="13">No scheduled trips in window</text>`;
    return;
  }

  // Choose a crisp 45-minute window starting near the start of rush peak
  const baseStart = Math.floor(inc[0] / 300) * 300;
  const winSpan = 2700; // 45 min slice for ultra-crisp legibility
  const winEnd = baseStart + winSpan;

  const incSlice = inc.filter((t) => t >= baseStart && t <= winEnd - 180).slice(0, 8);
  const outSlice = out.filter((t) => t >= baseStart && t <= winEnd + 900);

  const W = 540;
  const H = 176;
  const x0 = 86;
  const x1 = W - 18;
  const toX = (t) => x0 + (Math.max(0, Math.min(winSpan, t - baseStart)) / winSpan) * (x1 - x0);

  const yIn = 42;
  const yMid = 88;
  const yOut = 136;

  const cIn = modeStroke(transfer.from_label, transfer.from_mode);
  const cOut = modeStroke(transfer.to_label, transfer.to_mode);

  let html = "";

  // Subtle grid ticks every 10 min
  for (let offset = 0; offset <= winSpan; offset += 600) {
    const x = toX(baseStart + offset);
    html += `<line x1="${x.toFixed(1)}" y1="22" x2="${x.toFixed(1)}" y2="152" stroke="#E2DDD3" stroke-dasharray="2,3" stroke-width="1" />`;
    html += `<text x="${x.toFixed(1)}" y="14" text-anchor="middle" fill="#7A828E" font-size="11" font-family="JetBrains Mono, monospace">${fmtSecToHHMM(baseStart + offset)}</text>`;
  }

  // Track rails & labels
  html += `<line x1="${x0}" y1="${yIn}" x2="${x1}" y2="${yIn}" stroke="#D6CFC2" stroke-width="2" />`;
  html += `<line x1="${x0}" y1="${yOut}" x2="${x1}" y2="${yOut}" stroke="#D6CFC2" stroke-width="2" />`;

  html += `<text x="4" y="${yIn + 4}" fill="#15181C" font-size="11.5" font-weight="600">${escapeXml(transfer.from_label)}</text>`;
  html += `<text x="4" y="${yMid + 4}" fill="#7A828E" font-size="11">${lang === "bg" ? "Прекачв." : "Transfer"}</text>`;
  html += `<text x="4" y="${yOut + 4}" fill="#15181C" font-size="11.5" font-weight="600">${escapeXml(transfer.to_label)}</text>`;

  // Transfer connectors
  incSlice.forEach((arr, idx) => {
    const ready = arr + walk;
    const nextDep = outSlice.find((d) => d >= ready);
    if (nextDep === undefined) return;
    const waitSec = nextDep - ready;
    const waitColor = waitStatusColor(waitSec);

    const xArr = toX(arr);
    const xReady = toX(Math.min(winEnd, ready));
    const xDep = toX(Math.min(winEnd, nextDep));

    const stagger = incSlice.length > 4 ? (idx % 2 === 0 ? -11 : 11) : 0;
    const ly = yMid + stagger;
    const labelY = stagger <= 0 ? ly - 8 : ly + 17;

    const tip = `${transfer.from_label} ${fmtSecToHHMM(arr)} → ${lang === "bg" ? "пеша" : "walk"} ${(walk / 60).toFixed(1)}m → ${transfer.to_label} ${fmtSecToHHMM(nextDep)} (${lang === "bg" ? "чакане" : "wait"} ${(waitSec / 60).toFixed(1)}m)`;

    html += `<g>`;
    html += `<title>${escapeXml(tip)}</title>`;
    html += `<line x1="${xArr.toFixed(1)}" y1="${yIn + 5}" x2="${xArr.toFixed(1)}" y2="${ly}" stroke="${cIn}" stroke-width="1.3" stroke-opacity="0.6" />`;
    html += `<rect x="${xArr.toFixed(1)}" y="${ly - 4}" width="${Math.max(3, xReady - xArr).toFixed(1)}" height="8" rx="2" fill="#CFC8BA" />`;
    if (xDep > xReady) {
      html += `<rect x="${xReady.toFixed(1)}" y="${ly - 4}" width="${Math.max(3, xDep - xReady).toFixed(1)}" height="8" rx="2" fill="${waitColor}" fill-opacity="0.88" />`;
    }
    if (nextDep <= winEnd) {
      html += `<line x1="${xDep.toFixed(1)}" y1="${ly + 4}" x2="${xDep.toFixed(1)}" y2="${yOut - 6}" stroke="${waitColor}" stroke-width="1.3" />`;
    }
    const labelX = Math.min(x1 - 12, Math.max(x0 + 12, (xReady + xDep) / 2));
    html += `<text x="${labelX.toFixed(1)}" y="${labelY}" text-anchor="middle" fill="${waitColor}" stroke="#FFFFFF" stroke-width="3" paint-order="stroke" font-size="11" font-weight="600" font-family="JetBrains Mono, monospace">${(waitSec / 60).toFixed(1)}m</text>`;
    html += `</g>`;
  });

  // Incoming arrival circles
  incSlice.forEach((arr) => {
    html += `<circle cx="${toX(arr).toFixed(1)}" cy="${yIn}" r="5" fill="${cIn}" stroke="#fff" stroke-width="1.5"><title>${escapeXml(transfer.from_label)} ${fmtSecToHHMM(arr)}</title></circle>`;
  });

  // Outgoing departure markers
  outSlice
    .filter((d) => d >= baseStart && d <= winEnd)
    .forEach((dep) => {
      const x = toX(dep);
      html += `<rect x="${(x - 5).toFixed(1)}" y="${yOut - 5}" width="10" height="10" rx="2.5" fill="${cOut}" stroke="#fff" stroke-width="1.5"><title>${escapeXml(transfer.to_label)} ${fmtSecToHHMM(dep)}</title></rect>`;
    });

  // Compact footer legend
  const walkMin = (walk / 60).toFixed(1);
  html += `<g transform="translate(${x0}, 167)" font-size="11" fill="#525A65">
    <rect x="0" y="-7" width="10" height="7" rx="1.5" fill="#CFC8BA" />
    <text x="14" y="0">${lang === "bg" ? "Пеша" : "Walk"} ${walkMin}m</text>
    <rect x="96" y="-7" width="10" height="7" rx="1.5" fill="#16794B" />
    <text x="110" y="0">&lt;5m</text>
    <rect x="148" y="-7" width="10" height="7" rx="1.5" fill="#B97810" />
    <text x="162" y="0">5–9m</text>
    <rect x="206" y="-7" width="10" height="7" rx="1.5" fill="#C0362C" />
    <text x="220" y="0">&gt;9m</text>
    <text x="274" y="0" fill="#7A828E">${lang === "bg" ? "Посочете за точни часове" : "Hover bars for exact times"}</text>
  </g>`;

  svgEl.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svgEl.innerHTML = html;
}

/**
 * Renders side-by-side Before vs. After joint-corridor departure spacing
 * showing bus/tram clumping collapsing into even rhythmic departures.
 */
export function renderCorridorStrip(svgEl, corridor, lang = "en") {
  const baseDeps = corridor.baseline_departures || [];
  const optDeps = corridor.optimized_departures || [];
  if (!baseDeps.length) {
    svgEl.innerHTML = "";
    return;
  }

  const startSec = Math.floor(baseDeps[0].t_sec / 300) * 300;
  const span = 1800; // 30-minute rush slice shows clumps razor-clearly
  const endSec = startSec + span;

  const baseSlice = baseDeps.filter((d) => d.t_sec >= startSec && d.t_sec <= endSec);
  const optSlice = optDeps.filter((d) => d.t_sec >= startSec && d.t_sec <= endSec);

  const W = 540;
  const H = 166;
  const x0 = 92;
  const x1 = W - 16;
  const toX = (t) => x0 + ((t - startSec) / span) * (x1 - x0);

  let html = "";

  for (let off = 0; off <= span; off += 300) {
    const x = toX(startSec + off);
    html += `<line x1="${x.toFixed(1)}" y1="22" x2="${x.toFixed(1)}" y2="138" stroke="#E2DDD3" stroke-dasharray="2,3" stroke-width="1" />`;
    html += `<text x="${x.toFixed(1)}" y="14" text-anchor="middle" fill="#7A828E" font-size="11" font-family="JetBrains Mono, monospace">${fmtSecToHHMM(startSec + off)}</text>`;
  }

  function drawLane(deps, y, label, accentLabelColor) {
    let lane = `<text x="4" y="${y + 4}" fill="${accentLabelColor}" font-size="11.5" font-weight="600">${escapeXml(label)}</text>`;
    lane += `<line x1="${x0}" y1="${y}" x2="${x1}" y2="${y}" stroke="#D6CFC2" stroke-width="2" />`;

    // Highlight dead gaps > 240s (4 min) and clumps <= 30s
    for (let i = 1; i < deps.length; i++) {
      const gap = deps[i].t_sec - deps[i - 1].t_sec;
      const xa = toX(deps[i - 1].t_sec);
      const xb = toX(deps[i].t_sec);
      if (gap >= 240) {
        lane += `<rect x="${xa.toFixed(1)}" y="${y - 3}" width="${Math.max(2, xb - xa).toFixed(1)}" height="6" fill="#C0362C" fill-opacity="0.24" />`;
      }
    }

    // Stack markers vertically slightly if multiple vehicles depart within 30s (visible clumping!)
    let stackIdx = 0;
    deps.forEach((d, i) => {
      const x = toX(d.t_sec);
      const isClump =
        (i > 0 && d.t_sec - deps[i - 1].t_sec <= 30) ||
        (i + 1 < deps.length && deps[i + 1].t_sec - d.t_sec <= 30);
      if (i > 0 && d.t_sec - deps[i - 1].t_sec <= 30) {
        stackIdx += 1;
      } else {
        stackIdx = 0;
      }
      const cy = y - stackIdx * 9;
      const fill = isClump ? "#C0362C" : modeStroke(d.route, "");
      lane += `<circle cx="${x.toFixed(1)}" cy="${cy}" r="4.5" fill="${fill}" stroke="#fff" stroke-width="1.2"><title>${escapeXml(d.route)} · ${d.time}${isClump ? " (clumped)" : ""}</title></circle>`;
    });
    return lane;
  }

  html += drawLane(baseSlice, 56, lang === "bg" ? "Преди (ЦГМ)" : "Before (ЦГМ)", "#525A65");
  html += drawLane(optSlice, 114, lang === "bg" ? "След (0 нови)" : "After (0 Buses)", "#16794B");

  html += `<g transform="translate(${x0}, 156)" font-size="11" fill="#525A65">
    <circle cx="4" cy="-4" r="4" fill="#C0362C" />
    <text x="13" y="0">${lang === "bg" ? "Струпани (≤30 сек)" : "Clumped (≤30s apart)"}</text>
    <rect x="155" y="-8" width="14" height="7" fill="#C0362C" fill-opacity="0.28" />
    <text x="174" y="0">${lang === "bg" ? "Дълга пауза (≥4 мин)" : "Long gap (≥4m)"}</text>
    <circle cx="310" cy="-4" r="4" fill="#2F5D8A" />
    <text x="319" y="0">${lang === "bg" ? "Равномерен такт" : "Even spacing"}</text>
  </g>`;

  svgEl.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svgEl.innerHTML = html;
}

/**
 * Renders paired horizontal bars comparing Baseline vs. Optimized wait metrics.
 */
export function renderWaitComparison(svgEl, transfer, lang = "en") {
  const rows = [
    {
      label: lang === "bg" ? "Средно чакане" : "Mean wait",
      before: transfer.baseline_mean_wait_s / 60,
      after: transfer.optimized_mean_wait_s / 60,
      unit: "m",
    },
    {
      label: lang === "bg" ? "Медиана (P50)" : "Median (P50)",
      before: transfer.baseline_p50_wait_s / 60,
      after: transfer.optimized_p50_wait_s / 60,
      unit: "m",
    },
    {
      label: lang === "bg" ? "Най-лошо (P90)" : "Worst-case (P90)",
      before: transfer.baseline_p90_wait_s / 60,
      after: transfer.optimized_p90_wait_s / 60,
      unit: "m",
    },
  ];

  const maxVal = Math.max(12, ...rows.flatMap((r) => [r.before, r.after]));
  const W = 460;
  const rowH = 38;
  const H = rows.length * rowH + 24;
  const xLabel = 118;
  const barMax = W - xLabel - 66;

  let html = "";
  rows.forEach((r, idx) => {
    const y = 14 + idx * rowH;
    const wb = Math.max(4, (r.before / maxVal) * barMax);
    const wa = Math.max(4, (r.after / maxVal) * barMax);
    const afterColor = r.after <= r.before ? "#16794B" : "#B97810";

    html += `<text x="0" y="${y + 14}" fill="#525A65" font-size="12" font-weight="500">${escapeXml(r.label)}</text>`;
    // Before bar
    html += `<rect x="${xLabel}" y="${y}" width="${wb.toFixed(1)}" height="9" rx="2" fill="#BEB7AA" />`;
    html += `<text x="${(xLabel + wb + 6).toFixed(1)}" y="${y + 8}" fill="#7A828E" font-size="11" font-family="JetBrains Mono, monospace">${r.before.toFixed(1)}${r.unit}</text>`;
    // After bar
    html += `<rect x="${xLabel}" y="${y + 13}" width="${wa.toFixed(1)}" height="9" rx="2" fill="${afterColor}" />`;
    html += `<text x="${(xLabel + wa + 6).toFixed(1)}" y="${y + 21}" fill="${afterColor}" font-size="11" font-weight="600" font-family="JetBrains Mono, monospace">${r.after.toFixed(1)}${r.unit}</text>`;
  });

  html += `<g transform="translate(${xLabel}, ${H - 6})" font-size="11" fill="#525A65">
    <rect x="0" y="-8" width="10" height="7" rx="1.5" fill="#BEB7AA" />
    <text x="14" y="0">${lang === "bg" ? "Текущо ЦГМ" : "Current ЦГМ"}</text>
    <rect x="114" y="-8" width="10" height="7" rx="1.5" fill="#16794B" />
    <text x="128" y="0">${lang === "bg" ? "Оптимизирано (0 нови)" : "Optimized (0 buses)"}</text>
  </g>`;

  svgEl.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svgEl.innerHTML = html;
}
