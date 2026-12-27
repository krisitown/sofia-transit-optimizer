/**
 * 100% Empirical Sofia Public Transport Punctuality & Lateness Dashboard (Bulgarian).
 * Strictly zero dummy data: renders an honest awaiting-GPS state when
 * `has_empirical_data === false`, and automatically unlocks full interactive
 * charts, hour-by-hour curves, searchable leaderboard, and stop-by-stop delay
 * buildup once real non-holiday weekday GPS/RT data is collected.
 */

import { bgRouteLabel, fmtIntBg, formatBgPlace, modeClass } from "./i18n.js";

const MODE_LABELS_BG = {
  All: "Всички",
  Bus: "Автобуси",
  Tram: "Трамваи",
  Trolleybus: "Тролеи",
};

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function escapeXml(str) {
  return escapeHtml(str).replace(/'/g, "&apos;");
}

function fmtSignedMin(sec) {
  if (sec === null || sec === undefined || Number.isNaN(sec)) return "—";
  const m = sec / 60;
  const sign = m > 0.05 ? "+" : m < -0.05 ? "-" : "";
  return `${sign}${Math.abs(m).toFixed(1)} мин`;
}

function getSummaryForMode(bundle, modeKey) {
  if (modeKey === "All") return bundle.overall;
  return (bundle.by_mode || []).find((m) => m.mode === modeKey) || bundle.overall;
}

function renderHourlyCurveSvg(svgEl, byHour, modeKey) {
  if (!svgEl) return;
  if (!byHour || !byHour.length) {
    svgEl.setAttribute("viewBox", "0 0 540 160");
    svgEl.innerHTML = `<text x="270" y="84" text-anchor="middle" fill="#7A828E" font-size="12">Няма почасови данни</text>`;
    return;
  }

  const W = 540;
  const H = 200;
  const padL = 42;
  const padR = 16;
  const padT = 18;
  const padB = 34;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const pickVal = (pt) => {
    if (modeKey === "Bus" && pt.bus_mean_delay_s !== null && pt.bus_mean_delay_s !== undefined) return pt.bus_mean_delay_s / 60;
    if (modeKey === "Tram" && pt.tram_mean_delay_s !== null && pt.tram_mean_delay_s !== undefined) return pt.tram_mean_delay_s / 60;
    if (modeKey === "Trolleybus" && pt.trolley_mean_delay_s !== null && pt.trolley_mean_delay_s !== undefined) return pt.trolley_mean_delay_s / 60;
    return pt.mean_delay_s / 60;
  };

  const vals = byHour.map((pt) => pickVal(pt));
  const p90s = byHour.map((pt) => pt.p90_delay_s / 60);
  const maxY = Math.max(5, Math.ceil(Math.max(...p90s, ...vals, 3) + 0.5));
  const minY = Math.min(0, Math.floor(Math.min(...vals, 0)));
  const spanY = Math.max(1, maxY - minY);

  const xOf = (idx) => padL + (byHour.length === 1 ? plotW / 2 : (idx / (byHour.length - 1)) * plotW);
  const yOf = (v) => padT + plotH - ((v - minY) / spanY) * plotH;

  let html = "";

  // Horizontal grid + Y ticks
  const steps = 4;
  for (let i = 0; i <= steps; i++) {
    const val = minY + (spanY * i) / steps;
    const y = yOf(val);
    html += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#E6E0D4" stroke-width="1" />`;
    html += `<text x="${padL - 6}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#7A828E" font-size="10.5" font-family="JetBrains Mono, monospace">${val.toFixed(0)}м</text>`;
  }

  // +3 min on-time threshold dashed line
  if (3 <= maxY && 3 >= minY) {
    const y3 = yOf(3);
    html += `<line x1="${padL}" y1="${y3.toFixed(1)}" x2="${W - padR}" y2="${y3.toFixed(1)}" stroke="#C87E14" stroke-width="1" stroke-dasharray="4 3" />`;
    html += `<text x="${W - padR - 2}" y="${(y3 - 4).toFixed(1)}" text-anchor="end" fill="#B97810" font-size="10" font-weight="600">Праг +3 мин</text>`;
  }

  // P90 dashed line (only when viewing All, since P90 is network-wide)
  if (modeKey === "All" && byHour.length > 1) {
    const p90Pts = byHour.map((pt, i) => `${xOf(i).toFixed(1)},${yOf(pt.p90_delay_s / 60).toFixed(1)}`).join(" ");
    html += `<polyline fill="none" stroke="#C0362C" stroke-opacity="0.45" stroke-width="1.5" stroke-dasharray="4 3" points="${p90Pts}" />`;
  }

  // Mean delay area + main line
  if (byHour.length > 1) {
    const linePts = byHour.map((pt, i) => `${xOf(i).toFixed(1)},${yOf(vals[i]).toFixed(1)}`).join(" ");
    const baseY = yOf(Math.max(0, minY)).toFixed(1);
    const areaPts = `${xOf(0).toFixed(1)},${baseY} ${linePts} ${xOf(byHour.length - 1).toFixed(1)},${baseY}`;
    html += `<polygon points="${areaPts}" fill="#1F5CA8" fill-opacity="0.10" />`;
    html += `<polyline fill="none" stroke="#1F5CA8" stroke-width="2.4" stroke-linejoin="round" points="${linePts}" />`;
  }

  // Data points + X axis labels
  const labelEvery = byHour.length > 10 ? 2 : 1;
  byHour.forEach((pt, i) => {
    const x = xOf(i);
    const y = yOf(vals[i]);
    const dotCol = vals[i] > 3 ? "#C0362C" : vals[i] > 1.5 ? "#B97810" : "#16794B";
    html += `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="3.6" fill="${dotCol}" stroke="#FFFFFF" stroke-width="1.3"><title>${escapeXml(pt.label)}: средно ${fmtSignedMin(vals[i] * 60)} · P90 ${fmtSignedMin(pt.p90_delay_s)} · >3м: ${pt.late_over_3m_pct.toFixed(1)}%</title></circle>`;
    if (i % labelEvery === 0 || i === byHour.length - 1) {
      html += `<text x="${x.toFixed(1)}" y="${H - 12}" text-anchor="middle" fill="#636B77" font-size="10.5" font-family="JetBrains Mono, monospace">${escapeXml(pt.label)}</text>`;
    }
  });

  // Compact legend
  html += `<g transform="translate(${padL}, 12)" font-size="10.5" fill="#525A65">
    <line x1="0" y1="-3" x2="14" y2="-3" stroke="#1F5CA8" stroke-width="2.4" />
    <text x="18" y="0">Средно закъснение</text>
    ${modeKey === "All" ? `<line x1="142" y1="-3" x2="156" y2="-3" stroke="#C0362C" stroke-opacity="0.65" stroke-width="1.6" stroke-dasharray="4 3" /><text x="160" y="0">Най-лошо (P90)</text>` : ""}
  </g>`;

  svgEl.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svgEl.innerHTML = html;
}

function renderStopBuildupSvg(svgEl, stops) {
  if (!svgEl) return;
  if (!stops || !stops.length) {
    svgEl.setAttribute("viewBox", "0 0 460 120");
    svgEl.innerHTML = `<text x="230" y="64" text-anchor="middle" fill="#7A828E" font-size="12">Няма достатъчно спиркови наблюдения за тази линия.</text>`;
    return;
  }

  // Sample evenly to at most 16 readable bars if a long route has 35+ stops
  let display = stops;
  if (stops.length > 16) {
    const picked = [];
    for (let i = 0; i < 16; i++) {
      const idx = Math.round((i * (stops.length - 1)) / 15);
      picked.push(stops[idx]);
    }
    display = picked;
  }

  const W = 460;
  const H = 178;
  const padL = 38;
  const padR = 14;
  const padT = 18;
  const padB = 46;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const vals = display.map((s) => s.mean_delay_s / 60);
  const maxY = Math.max(4, Math.ceil(Math.max(...vals, 3) + 0.5));
  const minY = Math.min(0, Math.floor(Math.min(...vals, 0)));
  const spanY = Math.max(1, maxY - minY);
  const yOf = (v) => padT + plotH - ((v - minY) / spanY) * plotH;
  const zeroY = yOf(0);

  let html = "";
  for (let i = 0; i <= 3; i++) {
    const val = minY + (spanY * i) / 3;
    const y = yOf(val);
    html += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#E6E0D4" stroke-width="1" />`;
    html += `<text x="${padL - 5}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="#7A828E" font-size="10" font-family="JetBrains Mono, monospace">${val.toFixed(0)}м</text>`;
  }

  const slotW = plotW / display.length;
  const barW = Math.max(10, Math.min(28, slotW * 0.64));

  display.forEach((s, i) => {
    const v = s.mean_delay_s / 60;
    const cx = padL + i * slotW + slotW / 2;
    const yTop = Math.min(zeroY, yOf(v));
    const bh = Math.max(2, Math.abs(yOf(v) - zeroY));
    const col = v > 5 ? "#C0362C" : v > 3 ? "#D99B16" : v < -1 ? "#4B7BB5" : "#16794B";
    const bgName = formatBgPlace(s.stop_name_bg || s.stop_name_en);
    const shortName = bgName.length > 14 ? `${bgName.slice(0, 13)}…` : bgName;

    html += `<rect x="${(cx - barW / 2).toFixed(1)}" y="${yTop.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="2" fill="${col}"><title>#${s.stop_sequence} ${escapeXml(bgName)}: средно ${fmtSignedMin(s.mean_delay_s)} · P90 ${fmtSignedMin(s.p90_delay_s)} (${s.observations} набл.)</title></rect>`;
    if (display.length <= 8 || i === 0 || i === display.length - 1 || i === Math.floor(display.length / 2)) {
      html += `<text x="${cx.toFixed(1)}" y="${H - 28}" text-anchor="middle" fill="#636B77" font-size="9.5" font-family="JetBrains Mono, monospace">#${s.stop_sequence}</text>`;
      html += `<text x="${cx.toFixed(1)}" y="${H - 14}" text-anchor="middle" fill="#525A65" font-size="9.5">${escapeXml(shortName)}</text>`;
    }
  });

  svgEl.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svgEl.innerHTML = html;
}

export class PunctualityDashboardController {
  constructor(containerEl) {
    this.container = containerEl;
    this.bundle = null;
    this.modeFilter = "All"; // 'All' | 'Bus' | 'Tram' | 'Trolleybus'
    this.sortBy = "worst";   // 'worst' | 'best' | 'pain'
    this.searchQuery = "";
    this.selectedRouteId = null;
  }

  setData(bundle) {
    this.bundle = bundle;
    if (bundle && bundle.routes && bundle.routes.length && !this.selectedRouteId) {
      this.selectedRouteId = bundle.routes[0].route_id;
    }
    this.render();
  }

  render() {
    if (!this.container) return;
    const b = this.bundle;

    if (!b || !b.has_empirical_data || !b.overall) {
      this.renderEmptyState(b);
      return;
    }

    const summary = getSummaryForMode(b, this.modeFilter) || b.overall;
    const q = this.searchQuery.trim().toLowerCase();

    let routes = (b.routes || []).filter((r) => {
      if (this.modeFilter !== "All" && r.mode !== this.modeFilter) return false;
      if (q) {
        const lbl = `${r.route_short_name} ${r.route_label} ${bgRouteLabel(r.route_label)}`.toLowerCase();
        if (!lbl.includes(q)) return false;
      }
      return true;
    });

    if (this.sortBy === "best") {
      routes.sort((a, b2) => b2.on_time_pct - a.on_time_pct || a.mean_delay_s - b2.mean_delay_s);
    } else if (this.sortBy === "pain") {
      routes.sort((a, b2) => (b2.pain_index ?? -1) - (a.pain_index ?? -1) || b2.late_over_3m_pct - a.late_over_3m_pct);
    } else {
      routes.sort((a, b2) => b2.late_over_3m_pct - a.late_over_3m_pct || b2.mean_delay_s - a.mean_delay_s);
    }

    let selectedRoute = routes.find((r) => r.route_id === this.selectedRouteId) || routes[0] || null;
    if (selectedRoute) this.selectedRouteId = selectedRoute.route_id;

    const buckets = [
      { label: "Рано (< -1 мин)", pct: summary.early_pct, color: "#4B7BB5" },
      { label: "Навреме (-1..+3 мин)", pct: summary.on_time_pct, color: "#16794B" },
      { label: "Леко (+3..+5 мин)", pct: summary.slightly_late_pct, color: "#D99B16" },
      { label: "Закъснение (+5..+10 мин)", pct: summary.very_late_pct, color: "#D46B1E" },
      { label: "Тежко (> +10 мин)", pct: summary.severely_late_pct, color: "#C0362C" },
    ];

    const availableModes = ["All", ...(b.by_mode || []).map((m) => m.mode)];
    const exclNote =
      b.excluded_holiday_or_weekend_dates && b.excluded_holiday_or_weekend_dates.length
        ? ` · ${b.excluded_holiday_or_weekend_dates.length} празнични/почивни дни изключени`
        : "";

    this.container.innerHTML = `
      <div class="punct-toolbar">
        <div class="segmented" role="group" aria-label="Филтър по вид транспорт">
          ${availableModes
            .map(
              (m) =>
                `<button type="button" data-punct-mode="${escapeHtml(m)}" class="${this.modeFilter === m ? "active" : ""}">${escapeHtml(MODE_LABELS_BG[m] || m)}</button>`
            )
            .join("")}
        </div>
        <span class="mono punct-meta-pill">
          ${b.included_service_dates.length} делнични дни · ${fmtIntBg(b.total_observations)} реални спирки · ${b.capture_span_hours.toFixed(1)} ч запис${escapeHtml(exclNote)}
        </span>
      </div>

      <div class="punct-kpi-grid">
        <div class="punct-kpi-card">
          <span class="kpi-label">Навреме (-1 до +3 мин)</span>
          <span class="punct-kpi-val good mono">${summary.on_time_pct.toFixed(1)}%</span>
          <span class="kpi-sub">Рано (&lt; -1 мин): ${summary.early_pct.toFixed(1)}%</span>
        </div>
        <div class="punct-kpi-card">
          <span class="kpi-label">Закъснява (&gt; +3 мин)</span>
          <span class="punct-kpi-val ${summary.late_over_3m_pct >= 25 ? "bad" : "warn"} mono">${summary.late_over_3m_pct.toFixed(1)}%</span>
          <span class="kpi-sub">Над +5 мин: ${summary.late_over_5m_pct.toFixed(1)}% · Над +10 мин: ${summary.severely_late_pct.toFixed(1)}%</span>
        </div>
        <div class="punct-kpi-card">
          <span class="kpi-label">Средно / Най-лошо (P90)</span>
          <span class="punct-kpi-val mono">${fmtSignedMin(summary.mean_delay_s)}</span>
          <span class="kpi-sub">P50: ${fmtSignedMin(summary.p50_delay_s)} · P90: ${fmtSignedMin(summary.p90_delay_s)}</span>
        </div>
        <div class="punct-kpi-card">
          <span class="kpi-label">Средна скорост (GPS)</span>
          <span class="punct-kpi-val mono">${summary.mean_speed_kmh !== null && summary.mean_speed_kmh !== undefined ? `${summary.mean_speed_kmh.toFixed(1)} км/ч` : "—"}</span>
          <span class="kpi-sub">${fmtIntBg(summary.distinct_trips)} реални курса · ${summary.distinct_routes} линии</span>
        </div>
      </div>

      <div class="punct-surface">
        <div class="chart-header" style="margin-bottom:6px;">
          <h3 class="chart-title" style="font-size:14.5px;">Разпределение на точността (${escapeHtml(MODE_LABELS_BG[this.modeFilter] || this.modeFilter)})</h3>
          <span class="chart-note">Европейски стандарт: -1 до +3 мин = навреме</span>
        </div>
        <div class="punct-stacked-bar" aria-label="Разпределение на точността по интервали">
          ${buckets
            .map((bk) =>
              bk.pct > 0
                ? `<div style="width:${bk.pct.toFixed(2)}%;background:${bk.color}" title="${escapeHtml(bk.label)}: ${bk.pct.toFixed(1)}%"></div>`
                : ""
            )
            .join("")}
        </div>
        <div class="telemetry-legend" style="margin-top:8px;">
          ${buckets
            .map(
              (bk) =>
                `<span class="legend-item"><span class="dot" style="background:${bk.color};box-shadow:none;border:0"></span>${escapeHtml(bk.label)} <strong class="mono">${bk.pct.toFixed(1)}%</strong></span>`
            )
            .join("")}
        </div>
      </div>

      <div class="punct-two-col">
        <div class="punct-surface">
          <div class="chart-header">
            <h3 class="chart-title" style="font-size:14.5px;">Закъснение по часове на деня (05:00–23:00)</h3>
            <span class="chart-note">Реални делнични пристигания</span>
          </div>
          <div class="svg-scroll">
            <svg id="punctHourlySvg" role="img" aria-label="Почасова крива на закъсненията в София"></svg>
          </div>
          ${
            b.by_weekday && b.by_weekday.length
              ? `
            <div class="punct-weekday-strip">
              ${b.by_weekday
                .map(
                  (wd) => `
                <div class="punct-wd-chip">
                  <span class="punct-wd-name">${escapeHtml(wd.weekday_bg)}</span>
                  <span class="mono punct-wd-val">${fmtSignedMin(wd.mean_delay_s)}</span>
                  <span class="punct-wd-sub">&gt;3м: ${wd.late_over_3m_pct.toFixed(0)}%</span>
                </div>`
                )
                .join("")}
            </div>`
              : ""
          }
        </div>

        <div class="punct-surface" id="punctRouteInspector">
          ${this.buildRouteInspectorHtml(selectedRoute)}
        </div>
      </div>

      <div class="policy-surface">
        <div class="punct-table-header">
          <div>
            <h3 class="chart-title" style="font-size:14.5px;margin:0 0 2px;">Провери колко често закъснява твоята линия</h3>
            <p class="inspector-sub" style="margin:0;">Кликнете върху линия, за да видите натрупването на закъснението спирка по спирка.</p>
          </div>
          <div class="punct-table-controls">
            <input id="punctRouteSearch" type="search" value="${escapeHtml(this.searchQuery)}" placeholder="Търси линия (напр. 204, Трамвай 7)..." />
            <div class="segmented" role="group" aria-label="Сортиране на класацията">
              <button type="button" data-punct-sort="worst" class="${this.sortBy === "worst" ? "active" : ""}">Най-неточни</button>
              <button type="button" data-punct-sort="best" class="${this.sortBy === "best" ? "active" : ""}">Най-точни</button>
              <button type="button" data-punct-sort="pain" class="${this.sortBy === "pain" ? "active" : ""}">Закъснява + претъпкано</button>
            </div>
          </div>
        </div>
        <div class="table-scroll">
          <table class="data-table" id="punctRoutesTable">
            <thead>
              <tr>
                <th>Линия</th>
                <th>Навреме</th>
                <th>Закъснява (&gt;3м)</th>
                <th>Средно / P90</th>
                <th>Скорост</th>
                <th>Правостоящи</th>
              </tr>
            </thead>
            <tbody>
              ${
                routes.length
                  ? routes
                      .slice(0, 25)
                      .map((r) => {
                        const isSel = selectedRoute && r.route_id === selectedRoute.route_id;
                        const lateCls = r.late_over_3m_pct >= 35 ? "bad" : r.late_over_3m_pct >= 20 ? "warn" : "good";
                        return `
                        <tr class="clickable ${isSel ? "punct-row-selected" : ""}" data-punct-route="${escapeHtml(r.route_id)}">
                          <td><span class="route-tag ${modeClass(r.route_label, r.mode)}">${escapeHtml(bgRouteLabel(r.route_label))}</span></td>
                          <td class="mono">${r.on_time_pct.toFixed(1)}%</td>
                          <td><span class="delta-badge ${lateCls}">${r.late_over_3m_pct.toFixed(1)}%</span></td>
                          <td class="mono">${fmtSignedMin(r.mean_delay_s)} <span style="color:var(--ink-muted)">/ ${fmtSignedMin(r.p90_delay_s)}</span></td>
                          <td class="mono">${r.mean_speed_kmh !== null && r.mean_speed_kmh !== undefined ? `${r.mean_speed_kmh.toFixed(1)} км/ч` : "—"}</td>
                          <td class="mono">${r.standing_or_full_pct !== null && r.standing_or_full_pct !== undefined ? `${r.standing_or_full_pct.toFixed(0)}%` : "—"}</td>
                        </tr>`;
                      })
                      .join("")
                  : `<tr><td colspan="6" style="color:var(--ink-muted);text-align:center;">Няма намерени линии за това търсене.</td></tr>`
              }
            </tbody>
          </table>
        </div>
      </div>
    `;

    renderHourlyCurveSvg(this.container.querySelector("#punctHourlySvg"), b.by_hour || [], this.modeFilter);
    if (selectedRoute) {
      renderStopBuildupSvg(this.container.querySelector("#punctStopBuildupSvg"), selectedRoute.stop_buildup || []);
    }

    this.wireEvents();
  }

  buildRouteInspectorHtml(r) {
    if (!r) {
      return `<p class="inspector-sub">Изберете линия от таблицата по-долу.</p>`;
    }
    const bgLbl = bgRouteLabel(r.route_label);
    return `
      <div class="inspector-title-row" style="margin-bottom:8px;">
        <div>
          <h3 class="chart-title" style="font-size:15px;margin:0 0 3px;">
            Къде се губи времето: <span class="route-tag ${modeClass(r.route_label, r.mode)}">${escapeHtml(bgLbl)}</span>
          </h3>
          <p class="inspector-sub" style="margin:0;">${fmtIntBg(r.observations)} спиркови наблюдения · ${fmtIntBg(r.distinct_trips)} курса</p>
        </div>
        <span class="delta-badge ${r.late_over_3m_pct >= 35 ? "bad" : r.late_over_3m_pct >= 20 ? "warn" : "good"}">&gt;3м: ${r.late_over_3m_pct.toFixed(1)}%</span>
      </div>

      <div class="regime-strip" style="margin-bottom:10px;">
        <div class="regime-pill">
          <span class="regime-pill-period">Сутрешен пик</span>
          <span class="regime-pill-shift">${fmtSignedMin(r.am_mean_delay_s)}</span>
        </div>
        <div class="regime-pill">
          <span class="regime-pill-period">Денем</span>
          <span class="regime-pill-shift">${fmtSignedMin(r.midday_mean_delay_s)}</span>
        </div>
        <div class="regime-pill">
          <span class="regime-pill-period">Вечерен пик</span>
          <span class="regime-pill-shift">${fmtSignedMin(r.pm_mean_delay_s)}</span>
        </div>
      </div>

      <div class="svg-scroll">
        <svg id="punctStopBuildupSvg" role="img" aria-label="Натрупване на закъснението спирка по спирка"></svg>
      </div>

      <div class="punct-route-foot">
        <span>Рано (&lt;-1м): <strong class="mono">${r.early_pct.toFixed(1)}%</strong></span>
        <span>Навреме: <strong class="mono">${r.on_time_pct.toFixed(1)}%</strong></span>
        <span>Правостоящи: <strong class="mono">${r.standing_or_full_pct !== null && r.standing_or_full_pct !== undefined ? `${r.standing_or_full_pct.toFixed(0)}%` : "—"}</strong></span>
      </div>
    `;
  }

  renderEmptyState(b) {
    const excl = (b && b.excluded_holiday_or_weekend_dates) || [];
    const exclHtml = excl.length
      ? `<li><span class="mono" style="color:var(--status-good);font-weight:700;">✓</span><span><strong>Автоматично изключени празнични/почивни дни:</strong> ${escapeHtml(excl.join(", "))}</span></li>`
      : `<li><span class="mono" style="color:var(--status-good);font-weight:700;">✓</span><span><strong>Филтър за научна чистота:</strong> декемврийски празници и уикенди се изключват автоматично.</span></li>`;

    this.container.innerHTML = `
      <div class="punct-empty-grid">
        <div class="proof-panel">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px;">
            <h3 class="chart-title" style="font-size:15px;margin:0;">Статус на реалните GPS записи</h3>
            <span class="delta-badge warn">Очаква реални делнични данни</span>
          </div>
          <p class="inspector-sub" style="font-size:13.5px;line-height:1.55;margin:0 0 12px;">
            <strong>0% симулирани или измислени данни.</strong> За да бъде анализът „Колко често закъснява градският транспорт в София?“ напълно достоверен, таблото се попълва единствено от реални делнични GPS записи (<span class="mono">vehicle_positions</span> + <span class="mono">trip_updates</span>) от отворените потоци на ЦГМ.
          </p>
          <ul class="runtime-pending-checklist">
            <li><span class="mono" style="color:var(--status-warn);font-weight:700;">◷</span><span><strong>Записани делнични дни:</strong> <span class="mono">0</span> (стартира автоматично с първите делнични дни през януари).</span></li>
            ${exclHtml}
            <li><span class="mono" style="color:var(--status-good);font-weight:700;">✓</span><span><strong>Обхват:</strong> всички наземни линии (автобуси, трамваи, тролеи); метрото не излъчва живи GPS позиции в GTFS-RT.</span></li>
          </ul>
          <div class="runtime-pending-note" style="margin-top:12px;">
            <strong>Обновяване с 1 команда:</strong> след записване на данните в колектора, <code class="mono">sofia-opt punctuality --data-dir ./data --sync-docs docs/data</code> попълва цялото табло автоматично.
          </div>
        </div>

        <div class="policy-surface" style="padding:18px 20px;">
          <h3 class="chart-title" style="font-size:15px;margin:0 0 4px;">Какво ще показва таблото с реалните данни</h3>
          <p class="inspector-sub" style="margin:0 0 14px;">Всички графики и класации са изградени и тествани — активират се веднага при наличие на реални делнични записи:</p>
          <div class="punct-roadmap-list">
            <div class="punct-roadmap-item">
              <span class="how-num mono">1</span>
              <div><strong>Точност по интервали и по вид транспорт</strong><br /><span class="inspector-sub">Дял курсове рано (&lt; -1 мин), навреме (-1..+3 мин), +3..+5 мин, +5..+10 мин и &gt; +10 мин за автобуси, трамваи и тролеи.</span></div>
            </div>
            <div class="punct-roadmap-item">
              <span class="how-num mono">2</span>
              <div><strong>Почасова крива на трафика (05:00–23:00) и Понеделник–Петък</strong><br /><span class="inspector-sub">Точно в кои часове и дни градският транспорт изостава най-много спрямо разписанието.</span></div>
            </div>
            <div class="punct-roadmap-item">
              <span class="how-num mono">3</span>
              <div><strong>Търсачка и класация „Най-неточни / Най-точни линии“</strong><br /><span class="inspector-sub">Въвеждате своята линия и виждате средно закъснение, най-лош ден (P90) и реална скорост в км/ч.</span></div>
            </div>
            <div class="punct-roadmap-item">
              <span class="how-num mono">4</span>
              <div><strong>Натрупване спирка по спирка + „Закъснява И е претъпкано“</strong><br /><span class="inspector-sub">Показва точните спирки, където се губи времето, и комбинира закъснението с реалната заетост от ЦГМ.</span></div>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  wireEvents() {
    this.container.querySelectorAll("[data-punct-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this.modeFilter = btn.getAttribute("data-punct-mode") || "All";
        this.render();
      });
    });

    this.container.querySelectorAll("[data-punct-sort]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this.sortBy = btn.getAttribute("data-punct-sort") || "worst";
        this.render();
      });
    });

    const searchInput = this.container.querySelector("#punctRouteSearch");
    if (searchInput) {
      searchInput.addEventListener("input", (e) => {
        this.searchQuery = e.target.value;
        const pos = e.target.selectionStart;
        this.render();
        const nextInput = this.container.querySelector("#punctRouteSearch");
        if (nextInput) {
          nextInput.focus();
          if (pos !== null) nextInput.setSelectionRange(pos, pos);
        }
      });
    }

    this.container.querySelectorAll("[data-punct-route]").forEach((tr) => {
      tr.addEventListener("click", () => {
        this.selectedRouteId = tr.getAttribute("data-punct-route");
        this.render();
      });
    });
  }
}
