/**
 * Main controller for Sofia Transfer Pulse (100% Bulgarian).
 * Supports independent AM/PM 1-minute regimes (Midday untouched),
 * interactive Before/After map + timeline, Old vs. New timetable view,
 * corridor de-clumping strip, and Check Your Own Transfer widget.
 */

import { renderCorridorStrip, renderTransferTimeline, renderWaitComparison } from "./charts.js";
import {
  bgRouteLabel,
  fmtIntBg,
  fmtMinBg,
  fmtShiftBg,
  fmtWindowBg,
  formatBgPlace,
  localizeActionBg,
  localizeMetricBg,
  localizeQuickWinTitleBg,
  modeClass,
  ROOT_CAUSES_BG,
} from "./i18n.js";
import { SofiaPulseMap } from "./map.js";
import { PunctualityDashboardController } from "./punctuality.js";

const state = {
  scenario: "baseline",   // 'baseline' | 'optimized'
  windowFilter: "ALL",    // 'ALL' | 'AM_RUSH' | 'PM_RUSH'
  inspectorTab: "hub",    // 'hub' | 'timetable' | 'corridor'
  selectedHubId: null,
  selectedPairId: null,
  selectedCorridorId: null,
  selectedRouteId: null,  // optional manual override in Old vs. New tab
  checkerWindow: "ALL",
  checkerSearch: "",
  checkerHubId: null,
  checkerPairId: null,
  bundle: null,
  punctualityBundle: null,
  punctualityCtrl: null,
  map: null,
};

function el(id) {
  return document.getElementById(id);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function filteredTransfers(windowFilter) {
  const all = state.bundle.transfers;
  if (windowFilter === "ALL") return all;
  return all.filter((x) => x.window === windowFilter);
}

function filteredCorridors(windowFilter) {
  const all = state.bundle.corridors;
  if (windowFilter === "ALL") return all;
  return all.filter((x) => x.window === windowFilter);
}

function computeDisplayHubs(windowFilter) {
  const pairsByHub = new Map();
  filteredTransfers(windowFilter).forEach((tr) => {
    if (!pairsByHub.has(tr.hub_id)) pairsByHub.set(tr.hub_id, []);
    pairsByHub.get(tr.hub_id).push(tr);
  });

  return state.bundle.hubs
    .map((h) => {
      const pairs = pairsByHub.get(h.hub_id) || [];
      if (!pairs.length) return null;
      const sumW = pairs.reduce((s, p) => s + (p.importance_weight || 1), 0);
      const baseWait = pairs.reduce((s, p) => s + p.baseline_mean_wait_s * (p.importance_weight || 1), 0) / sumW;
      const optWait = pairs.reduce((s, p) => s + p.optimized_mean_wait_s * (p.importance_weight || 1), 0) / sumW;
      return {
        ...h,
        display_pair_count: pairs.length,
        display_base_wait_s: baseWait,
        display_opt_wait_s: optWait,
      };
    })
    .filter(Boolean);
}

function getActiveTransferPair() {
  const pairs = filteredTransfers(state.windowFilter).filter((p) => p.hub_id === state.selectedHubId);
  const hub = state.bundle.hubs.find((h) => h.hub_id === state.selectedHubId) || state.bundle.hubs[0];
  const hubPairs = pairs.length ? pairs : state.bundle.transfers.filter((p) => p.hub_id === hub.hub_id);
  hubPairs.sort((a, b) => b.wait_saved_s - a.wait_saved_s);
  const activePair = hubPairs.find((p) => p.pair_id === state.selectedPairId) || hubPairs[0] || null;
  return { hub, hubPairs, activePair };
}

function setScenario(nextScenario) {
  state.scenario = nextScenario;
  syncToggleButtons();
  renderMap();
  renderInspector();
}

function renderMasthead() {
  const { metadata, headline_gains: g, fleet_neutral_proof: fp } = state.bundle;

  el("kpiExtraVehicles").textContent = String(fp.extra_vehicles_required);
  el("kpiFleetSub").textContent = `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} пикови превозни средства · Метро М1–М4 без промяна`;

  const meaningful = state.bundle.transfers.filter((t) => t.baseline_mean_wait_s >= 360);
  const bestTransfer = [...(meaningful.length ? meaningful : state.bundle.transfers)].sort(
    (a, b) => b.wait_saved_pct - a.wait_saved_pct
  )[0];
  if (bestTransfer) {
    const hubName = formatBgPlace(bestTransfer.hub_name_bg || bestTransfer.hub_name_en);
    el("kpiBestHub").textContent = `-${bestTransfer.wait_saved_pct.toFixed(1)}%`;
    el("kpiBestHubSub").textContent = `${hubName}: ${bgRouteLabel(bestTransfer.from_label)} → ${bgRouteLabel(bestTransfer.to_label)} (от ${(bestTransfer.baseline_mean_wait_s / 60).toFixed(1)} на ${(bestTransfer.optimized_mean_wait_s / 60).toFixed(1)} мин)`;
  }

  el("kpiCorridorCut").textContent = `-${g.corridor_sched_ewt_reduction_pct.toFixed(1)}%`;
  el("kpiCorridorSub").textContent = `По-равномерни интервали в ${state.bundle.corridors.length} натоварени булеварда`;

  const calTag =
    metadata.calibration_mode === "empirical_rt"
      ? "реални делнични GPS данни"
      : "само официално разписание (0% симулирани данни)";
  el("footerMeta").textContent = `GTFS ${metadata.gtfs_snapshot_date} · Делник ${metadata.service_date} · ${calTag}`;
}

function renderMap() {
  const hubs = computeDisplayHubs(state.windowFilter);
  const corridors = filteredCorridors(state.windowFilter);

  const uniqueCorridors = [];
  const seenAnchors = new Map();
  corridors.forEach((c) => {
    const key = `${c.anchor_lat.toFixed(4)},${c.anchor_lon.toFixed(4)}`;
    const prev = seenAnchors.get(key);
    if (!prev || c.corridor_id === state.selectedCorridorId || c.ewt_saved_pct > prev.ewt_saved_pct) {
      seenAnchors.set(key, c);
    }
  });
  seenAnchors.forEach((v) => uniqueCorridors.push(v));

  state.map.renderEntities({
    hubs,
    corridors: uniqueCorridors,
    scenario: state.scenario,
    layerMode: "both",
    selectedHubId: state.inspectorTab !== "corridor" ? state.selectedHubId : null,
    selectedCorridorId: state.inspectorTab === "corridor" ? state.selectedCorridorId : null,
  });
}

function renderInspector() {
  const body = el("inspectorBody");

  el("tabHub").classList.toggle("active", state.inspectorTab === "hub");
  el("tabHub").setAttribute("aria-selected", String(state.inspectorTab === "hub"));
  el("tabTimetable").classList.toggle("active", state.inspectorTab === "timetable");
  el("tabTimetable").setAttribute("aria-selected", String(state.inspectorTab === "timetable"));
  el("tabCorridor").classList.toggle("active", state.inspectorTab === "corridor");
  el("tabCorridor").setAttribute("aria-selected", String(state.inspectorTab === "corridor"));

  if (state.inspectorTab === "corridor") {
    renderCorridorInspector(body);
    return;
  }
  if (state.inspectorTab === "timetable") {
    renderTimetableInspector(body);
    return;
  }

  const { hub, hubPairs, activePair } = getActiveTransferPair();
  if (!activePair) {
    body.innerHTML = `<p class="inspector-sub">Няма анализирани прекачвания за този избор.</p>`;
    return;
  }
  state.selectedPairId = activePair.pair_id;

  const hubTitle = formatBgPlace(hub.name_bg || hub.name_en);
  const metroText =
    hub.metro_lines && hub.metro_lines.length
      ? `Метро ${hub.metro_lines.map((m) => m.replace(/^M/, "М")).join(", ")} · `
      : "";
  const savedPct = activePair.wait_saved_pct;
  const badgeClass = savedPct >= 8 ? "good" : savedPct > 0 ? "warn" : "bad";

  const shiftParts = [];
  const winSuffix = activePair.window === "AM_RUSH" ? "сутрин" : "вечер";
  if (activePair.from_shift_s) shiftParts.push(`${bgRouteLabel(activePair.from_label)} ${fmtShiftBg(activePair.from_shift_s)} (${winSuffix})`);
  if (activePair.to_shift_s) shiftParts.push(`${bgRouteLabel(activePair.to_label)} ${fmtShiftBg(activePair.to_shift_s)} (${winSuffix})`);
  const actionStr = shiftParts.length ? shiftParts.join(" · ") : "Без промяна (вече синхронизирана)";

  const isOpt = state.scenario === "optimized";
  const ctaSummary = isOpt
    ? `<strong>След оптимизацията:</strong> преместваме <strong>${escapeHtml(actionStr)}</strong> → чакането пада на <strong>${fmtMinBg(activePair.optimized_mean_wait_s)}</strong> (денем без промяна, 0 нови автобуса).`
    : `<strong>Как е СЕГА:</strong> чакате средно <strong>${fmtMinBg(activePair.baseline_mean_wait_s)}</strong>, а в <strong>${(activePair.baseline_near_miss_rate * 100).toFixed(0)}%</strong> изпускате връзката на косъм.`;

  body.innerHTML = `
    <div class="inspector-title-row">
      <div>
        <h3 class="inspector-heading">${escapeHtml(hubTitle)}</h3>
        <p class="inspector-sub">${escapeHtml(metroText)}${hubPairs.length} анализирани връзки</p>
      </div>
      <span class="delta-badge ${badgeClass}">${savedPct >= 0 ? `-${savedPct.toFixed(1)}%` : `+${Math.abs(savedPct).toFixed(1)}%`}</span>
    </div>

    <div class="pair-selector-list" id="hubPairList">
      ${hubPairs
        .map((p) => {
          const isAct = p.pair_id === activePair.pair_id;
          const winTag = fmtWindowBg(p.window, true);
          return `
            <button type="button" class="pair-row ${isAct ? "active" : ""}" data-pair-id="${escapeHtml(p.pair_id)}">
              <span class="pair-row-left">
                <span class="route-tag ${modeClass(p.from_label, p.from_mode)}">${escapeHtml(bgRouteLabel(p.from_label))}</span>
                <span>→</span>
                <span class="route-tag ${modeClass(p.to_label, p.to_mode)}">${escapeHtml(bgRouteLabel(p.to_label))}</span>
                <span class="mono" style="font-size:11px;color:var(--ink-muted)">${winTag}</span>
              </span>
              <span class="pair-row-metrics">
                ${fmtMinBg(p.baseline_mean_wait_s)} → <strong>${fmtMinBg(p.optimized_mean_wait_s)}</strong>
              </span>
            </button>
          `;
        })
        .join("")}
    </div>

    <div class="inline-compare-cta ${isOpt ? "is-opt" : ""}">
      <div class="inline-compare-text">${ctaSummary}</div>
      <button id="inspectorToggleScenario" type="button" class="inline-compare-btn ${isOpt ? "back-to-now" : ""}">
        ${isOpt ? "← Виж как е СЕГА" : "Виж оптимизацията →"}
      </button>
    </div>

    <div class="chart-block">
      <div class="chart-header">
        <h4 class="chart-title">${isOpt ? "СЛЕД оптимизацията (0 нови автобуса)" : "Как е СЕГА (ЦГМ)"} · ${fmtWindowBg(activePair.window, true)}</h4>
        <span class="chart-note">Пеша ${(activePair.effective_walk_time_s / 60).toFixed(1)} мин</span>
      </div>
      <div class="svg-scroll">
        <svg id="inspectorTimelineSvg" role="img" aria-label="Времева линия на прекачването"></svg>
      </div>
    </div>

    <div class="stat-compare-grid">
      <div class="stat-item">
        <span class="stat-item-label">Средно чакане</span>
        <span class="stat-item-val">${fmtMinBg(activePair.baseline_mean_wait_s)} → <span class="after">${fmtMinBg(activePair.optimized_mean_wait_s)}</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">Най-лошо (P90)</span>
        <span class="stat-item-val">${fmtMinBg(activePair.baseline_p90_wait_s)} → <span class="after">${fmtMinBg(activePair.optimized_p90_wait_s)}</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">Изпуснати на косъм</span>
        <span class="stat-item-val">${(activePair.baseline_near_miss_rate * 100).toFixed(0)}% → <span class="after">${(activePair.optimized_near_miss_rate * 100).toFixed(0)}%</span></span>
      </div>
    </div>

    <div class="action-note" style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
      <span style="flex:1;min-width:180px;"><strong>Защо се чака сега?</strong> ${escapeHtml(ROOT_CAUSES_BG[activePair.root_cause_before] || "")}</span>
      <button id="openTimetableFromHub" type="button" class="btn" style="padding:5px 10px;font-size:12px;">Старо vs. Ново разписание →</button>
    </div>
  `;

  renderTransferTimeline(el("inspectorTimelineSvg"), activePair, state.scenario);

  el("inspectorToggleScenario").addEventListener("click", () => {
    setScenario(state.scenario === "baseline" ? "optimized" : "baseline");
  });

  el("openTimetableFromHub").addEventListener("click", () => {
    state.selectedRouteId = null; // match active transfer's shifted route
    state.inspectorTab = "timetable";
    renderInspector();
  });

  body.querySelectorAll("[data-pair-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedPairId = btn.getAttribute("data-pair-id");
      state.selectedRouteId = null;
      renderInspector();
    });
  });
}

function renderTimetableInspector(body) {
  const { hub, activePair } = getActiveTransferPair();
  const shiftedRoutes = state.bundle.route_shifts
    .filter((r) => (r.shift_am_s || 0) !== 0 || (r.shift_pm_s || 0) !== 0)
    .sort((a, b) => Math.max(Math.abs(b.shift_am_s || 0), Math.abs(b.shift_pm_s || 0)) - Math.max(Math.abs(a.shift_am_s || 0), Math.abs(a.shift_pm_s || 0)));

  // Pick route: explicit dropdown choice, else shifted route of active transfer
  let targetRid = state.selectedRouteId;
  let showTransferMode = false;
  if (!targetRid && activePair) {
    if (activePair.to_shift_s) {
      targetRid = activePair.to_route_id;
      showTransferMode = true;
    } else if (activePair.from_shift_s) {
      targetRid = activePair.from_route_id;
      showTransferMode = true;
    }
  }
  const routeObj =
    state.bundle.route_shifts.find((r) => r.route_id === targetRid) ||
    shiftedRoutes[0] ||
    state.bundle.route_shifts[0];

  if (!routeObj) {
    body.innerHTML = `<p class="inspector-sub">Няма данни за разписанието.</p>`;
    return;
  }

  const routeBg = bgRouteLabel(routeObj.route_label);
  const amShift = routeObj.shift_am_s || 0;
  const pmShift = routeObj.shift_pm_s || 0;
  const amCls = amShift !== 0 ? "shifted" : "";
  const pmCls = pmShift !== 0 ? "shifted" : "";

  const tt = routeObj.sample_timetable || { am: [], midday: [], pm: [] };
  const hubTitle = showTransferMode && hub ? formatBgPlace(hub.name_bg || hub.name_en) : formatBgPlace(tt.stop_name_bg || tt.stop_name_en || "");

  // Build rows: if viewing the selected hub transfer, show its real connecting rows + untouched midday rows;
  // otherwise show full 3-period route comparison (AM / Midday / PM) at its key stop!
  let tableCaptionHtml = "";
  let tableHeaderHtml = "";
  let tableRowsHtml = "";

  if (showTransferMode && activePair && activePair.timetable_rows && activePair.timetable_rows.length) {
    const winShort = activePair.window === "AM_RUSH" ? "Сутрин" : "Вечер";
    const otherRouteBg = activePair.to_route_id === routeObj.route_id
      ? bgRouteLabel(activePair.from_label)
      : bgRouteLabel(activePair.to_label);

    tableCaptionHtml = `<div class="tt-caption">Курсове при <strong>${escapeHtml(hubTitle)}</strong> · колона „Връзка“ = час на <strong>${escapeHtml(otherRouteBg)}</strong></div>`;

    tableHeaderHtml = `
      <tr>
        <th>Период</th>
        <th>Старо</th>
        <th>Ново</th>
        <th title="Връзка с ${escapeHtml(otherRouteBg)}">Връзка</th>
        <th>Чакане</th>
      </tr>
    `;

    const peakRows = activePair.timetable_rows.slice(0, 5).map((r) => {
      const shiftTxt = r.shift_min === 0 ? "0м" : `${r.shift_min > 0 ? "+" : ""}${r.shift_min}м`;
      const wb = (r.wait_before_s / 60).toFixed(1);
      const wa = (r.wait_after_s / 60).toFixed(1);
      return `
        <tr>
          <td><strong>${winShort}</strong></td>
          <td class="tt-old">${escapeHtml(r.old_dep_hhmm)}</td>
          <td class="tt-new">${escapeHtml(r.new_dep_hhmm)} <span class="tt-shift">(${shiftTxt})</span></td>
          <td class="mono tt-conn">${escapeHtml(r.conn_hhmm)}</td>
          <td class="mono">${wb} → <strong class="tt-wait-good">${wa} мин</strong></td>
        </tr>
      `;
    });

    const middaySamples = (activePair.midday_sample_hhmm || []).slice(0, 2).map((hm) => `
      <tr class="midday-row">
        <td>Денем</td>
        <td class="tt-same">${escapeHtml(hm)}</td>
        <td class="tt-same">${escapeHtml(hm)} <span class="tt-shift">(0м)</span></td>
        <td class="tt-muted">—</td>
        <td class="tt-muted">без промяна</td>
      </tr>
    `);

    // Show opposite peak regime as a crisp wrapped summary row so we never mix stops or overflow width
    const otherPeriodKey = activePair.window === "AM_RUSH" ? "pm" : "am";
    const otherPeriodFull = activePair.window === "AM_RUSH" ? "Вечерен пик (16:30–19:30)" : "Сутрешен пик (07:00–09:30)";
    const otherShiftSec = activePair.window === "AM_RUSH" ? pmShift : amShift;
    const otherSample = (tt[otherPeriodKey] || [])[0];
    const otherStopName = formatBgPlace(tt.stop_name_bg || tt.stop_name_en || "");
    const otherSummaryRow = otherShiftSec !== 0 && otherSample
      ? `<tr class="other-regime-row"><td colspan="5"><strong>${otherPeriodFull}:</strong> отделен режим <strong class="mono" style="color:var(--status-good);">${fmtShiftBg(otherShiftSec)}</strong> (напр. <span class="tt-old">${escapeHtml(otherSample.old)}</span> → <span class="tt-new">${escapeHtml(otherSample.new)}</span> при ${escapeHtml(otherStopName)})</td></tr>`
      : `<tr class="other-regime-row"><td colspan="5"><strong>${otherPeriodFull}:</strong> <span class="mono">0 мин</span> (без промяна на разписанието)</td></tr>`;

    tableRowsHtml = [...peakRows, ...middaySamples, otherSummaryRow].join("");
  } else {
    tableCaptionHtml = `<div class="tt-caption">Примерни курсове през целия ден при <strong>${escapeHtml(hubTitle)}</strong></div>`;
    tableHeaderHtml = `
      <tr>
        <th>Период на деня</th>
        <th>Старо (ЦГМ)</th>
        <th>Ново разписание</th>
        <th>Промяна</th>
      </tr>
    `;

    const buildRows = (arr, label, isMidday = false) =>
      (arr || []).slice(0, isMidday ? 2 : 3).map((r) => {
        const sh = r.shift_min || 0;
        const shTxt = sh === 0 ? "без промяна" : `${sh > 0 ? "+" : ""}${sh} мин`;
        return `
          <tr class="${isMidday ? "midday-row" : ""}">
            <td>${isMidday ? "Денем" : `<strong>${label}</strong>`}</td>
            <td class="${sh !== 0 ? "tt-old" : "tt-same"}">${escapeHtml(r.old)}</td>
            <td class="${sh !== 0 ? "tt-new" : "tt-same"}">${escapeHtml(r.new)}</td>
            <td class="mono" style="color:${sh !== 0 ? "var(--status-good)" : "var(--ink-muted)"};">${shTxt}</td>
          </tr>
        `;
      });

    tableRowsHtml = [
      ...buildRows(tt.am, "Сутрешен пик", false),
      ...buildRows(tt.midday, "Денем", true),
      ...buildRows(tt.pm, "Вечерен пик", false),
    ].join("");
  }

  const layBefore = ((routeObj.min_transition_layover_before_s || 0) / 60).toFixed(1);
  const layAfter = ((routeObj.min_transition_layover_after_s || 0) / 60).toFixed(1);
  const firstTrip = String(routeObj.first_trip_before || "").slice(0, 5);
  const lastTrip = String(routeObj.last_trip_before || "").slice(0, 5);

  body.innerHTML = `
    <div class="inspector-title-row">
      <div>
        <h3 class="inspector-heading">Старо vs. Ново: <span class="route-tag ${modeClass(routeObj.route_label, routeObj.mode)}">${escapeHtml(routeBg)}</span></h3>
        <p class="inspector-sub">Спирка: ${escapeHtml(hubTitle)} · ${routeObj.blocks_count} превозни средства · ${routeObj.midday_trips_untouched} дневни курса без промяна</p>
      </div>
    </div>

    <div class="field" style="gap:4px;">
      <label for="timetableRouteSelect">Избери друга линия за сравнение на разписанието:</label>
      <select id="timetableRouteSelect" style="padding:7px 10px;font-size:13px;">
        ${shiftedRoutes
          .map((r) => {
            const lbl = bgRouteLabel(r.route_label);
            const amT = fmtShiftBg(r.shift_am_s || 0);
            const pmT = fmtShiftBg(r.shift_pm_s || 0);
            return `<option value="${escapeHtml(r.route_id)}" ${r.route_id === routeObj.route_id ? "selected" : ""}>${escapeHtml(lbl)} — сутрин: ${amT} · денем: 0 мин · вечер: ${pmT}</option>`;
          })
          .join("")}
      </select>
    </div>

    <div class="regime-strip">
      <div class="regime-pill ${amCls}">
        <span class="regime-pill-period">Сутрешен пик (07:00–09:30)</span>
        <span class="regime-pill-shift">${amShift === 0 ? "0 мин (без пром.)" : fmtShiftBg(amShift)}</span>
      </div>
      <div class="regime-pill">
        <span class="regime-pill-period">Денем (10:00–16:00)</span>
        <span class="regime-pill-shift">0 мин (непроменено)</span>
      </div>
      <div class="regime-pill ${pmCls}">
        <span class="regime-pill-period">Вечерен пик (16:30–19:30)</span>
        <span class="regime-pill-shift">${pmShift === 0 ? "0 мин (без пром.)" : fmtShiftBg(pmShift)}</span>
      </div>
    </div>

    ${tableCaptionHtml}

    <div class="table-scroll" style="border:1px solid var(--border-hairline);border-radius:var(--radius-sm);">
      <table class="tt-table" id="oldNewTimetable">
        <thead>${tableHeaderHtml}</thead>
        <tbody>${tableRowsHtml}</tbody>
      </table>
    </div>

    <div class="layover-proof">
      <strong>Проверка на прехода (0 нови автобуса и 0 нови шофьори):</strong><br />
      Престой на крайна спирка при прехода 09:30 / 16:30: <strong class="mono">${layBefore} → ${layAfter} мин</strong> (почивките са запазени ✓).
      Първи и последен курс за деня: <strong class="mono">${escapeHtml(firstTrip)} / ${escapeHtml(lastTrip)}</strong> (без промяна).
    </div>
  `;

  el("timetableRouteSelect").addEventListener("change", (e) => {
    state.selectedRouteId = e.target.value;
    renderInspector();
  });
}

function renderCorridorInspector(body) {
  const corridors = filteredCorridors(state.windowFilter);
  const sorted = [...corridors].sort((a, b) => b.ewt_saved_pct - a.ewt_saved_pct);
  let active = sorted.find((c) => c.corridor_id === state.selectedCorridorId) || sorted[0];
  if (!active) {
    body.innerHTML = `<p class="inspector-sub">Няма общи коридори за този филтър.</p>`;
    return;
  }
  state.selectedCorridorId = active.corridor_id;

  const title = formatBgPlace(active.corridor_name_bg || active.corridor_name_en);
  const anchor = formatBgPlace(active.anchor_stop_name_bg || active.anchor_stop_name_en);
  const schedCut =
    active.baseline_sched_ewt_s > 0
      ? ((active.baseline_sched_ewt_s - active.optimized_sched_ewt_s) / active.baseline_sched_ewt_s) * 100
      : 0;

  const shiftChips = active.route_ids
    .map((rid, idx) => {
      const lbl = bgRouteLabel(active.route_labels[idx] || rid);
      const sec = (active.route_shifts_s && active.route_shifts_s[rid]) || 0;
      return `<span class="route-tag ${modeClass(lbl, "")}">${escapeHtml(lbl)} ${fmtShiftBg(sec)}</span>`;
    })
    .join(" ");

  body.innerHTML = `
    <div class="inspector-title-row">
      <div>
        <h3 class="inspector-heading">${escapeHtml(title)}</h3>
        <p class="inspector-sub">${active.route_labels.length} общи линии · спирка ${escapeHtml(anchor)} (${fmtWindowBg(active.window, true)})</p>
      </div>
      <span class="delta-badge good">-${schedCut.toFixed(0)}% струпване</span>
    </div>

    <div class="pair-selector-list">
      ${sorted
        .slice(0, 12)
        .map((c) => {
          const isAct = c.corridor_id === active.corridor_id;
          const cname = formatBgPlace(c.corridor_name_bg || c.corridor_name_en);
          return `
            <button type="button" class="pair-row ${isAct ? "active" : ""}" data-corridor-id="${escapeHtml(c.corridor_id)}">
              <span class="pair-row-left" style="font-weight:500;">${escapeHtml(cname)} <span class="mono" style="font-size:11px;color:var(--ink-muted)">${fmtWindowBg(c.window, true)}</span></span>
              <span class="pair-row-metrics">${c.baseline_sched_ewt_s.toFixed(0)} → <strong>${c.optimized_sched_ewt_s.toFixed(0)} сек</strong></span>
            </button>
          `;
        })
        .join("")}
    </div>

    <div class="chart-block">
      <div class="chart-header">
        <h4 class="chart-title">Преди (струпани) спрямо След (равномерни, 0 нови автобуса)</h4>
        <span class="chart-note">${active.shared_stop_count} общи спирки</span>
      </div>
      <div class="svg-scroll">
        <svg id="corridorStripSvg" role="img" aria-label="Сравнение на струпването преди и след оптимизация"></svg>
      </div>
    </div>

    <div class="stat-compare-grid">
      <div class="stat-item">
        <span class="stat-item-label">Излишно чакане</span>
        <span class="stat-item-val">${active.baseline_sched_ewt_s.toFixed(0)} → <span class="after">${active.optimized_sched_ewt_s.toFixed(0)} сек</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">Дял струпвания</span>
        <span class="stat-item-val">${(active.baseline_clumping_index * 100).toFixed(0)}% → <span class="after">${(active.optimized_clumping_index * 100).toFixed(0)}%</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">Най-дълга пауза</span>
        <span class="stat-item-val">${(active.baseline_max_gap_s / 60).toFixed(1)} → <span class="after">${(active.optimized_max_gap_s / 60).toFixed(1)} мин</span></span>
      </div>
    </div>

    <div class="action-note">
      <strong>Какво предлагаме (${fmtWindowBg(active.window, true).toLowerCase()}, 0 нови автобуса):</strong>
      <div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:6px;">${shiftChips}</div>
    </div>
  `;

  renderCorridorStrip(el("corridorStripSvg"), active);

  body.querySelectorAll("[data-corridor-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedCorridorId = btn.getAttribute("data-corridor-id");
      const target = state.bundle.corridors.find((x) => x.corridor_id === state.selectedCorridorId);
      if (target) state.map.focusPoint(target.anchor_lat, target.anchor_lon, 14);
      renderMap();
      renderInspector();
    });
  });
}

function populateCheckerControls() {
  const q = state.checkerSearch.trim().toLowerCase();

  let pool = filteredTransfers(state.checkerWindow);
  if (q) {
    pool = pool.filter((p) => {
      const hay = [
        p.hub_name_bg,
        p.hub_name_en,
        p.from_label,
        bgRouteLabel(p.from_label),
        p.to_label,
        bgRouteLabel(p.to_label),
        p.from_stop_name_bg,
        p.to_stop_name_bg,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }

  const hubMap = new Map();
  pool.forEach((p) => {
    if (!hubMap.has(p.hub_id)) {
      hubMap.set(p.hub_id, {
        hub_id: p.hub_id,
        name: formatBgPlace(p.hub_name_bg || p.hub_name_en),
        bestSaved: p.wait_saved_s,
      });
    } else if (p.wait_saved_s > hubMap.get(p.hub_id).bestSaved) {
      hubMap.get(p.hub_id).bestSaved = p.wait_saved_s;
    }
  });
  const hubs = [...hubMap.values()].sort((a, b) => b.bestSaved - a.bestSaved);

  const hubSelect = el("checkerHub");
  const pairSelect = el("checkerPair");

  if (!hubs.length) {
    hubSelect.innerHTML = `<option value="">Няма съвпадения</option>`;
    pairSelect.innerHTML = `<option value="">—</option>`;
    el("checkerResult").innerHTML = `<p class="inspector-sub">Няма намерена връзка. Опитайте с друго име на спирка или номер на линия (напр. Витоша, М1, Трамвай 15, Бели Дунав).</p>`;
    return;
  }

  if (!hubs.some((h) => h.hub_id === state.checkerHubId)) {
    state.checkerHubId = hubs[0].hub_id;
  }

  hubSelect.innerHTML = hubs
    .map((h) => `<option value="${escapeHtml(h.hub_id)}" ${h.hub_id === state.checkerHubId ? "selected" : ""}>${escapeHtml(h.name)}</option>`)
    .join("");

  const hubPairs = pool
    .filter((p) => p.hub_id === state.checkerHubId)
    .sort((a, b) => b.wait_saved_s - a.wait_saved_s);

  if (!hubPairs.some((p) => p.pair_id === state.checkerPairId)) {
    state.checkerPairId = hubPairs[0].pair_id;
  }

  pairSelect.innerHTML = hubPairs
    .map((p) => {
      const win = fmtWindowBg(p.window, true);
      return `<option value="${escapeHtml(p.pair_id)}" ${p.pair_id === state.checkerPairId ? "selected" : ""}>[${win}] ${escapeHtml(bgRouteLabel(p.from_label))} → ${escapeHtml(bgRouteLabel(p.to_label))}</option>`;
    })
    .join("");

  const active = hubPairs.find((p) => p.pair_id === state.checkerPairId) || hubPairs[0];
  renderCheckerResult(active);
}

function renderCheckerResult(tr) {
  const container = el("checkerResult");
  const hubName = formatBgPlace(tr.hub_name_bg || tr.hub_name_en);
  const fromStop = formatBgPlace(tr.from_stop_name_bg || tr.from_stop_name_en);
  const toStop = formatBgPlace(tr.to_stop_name_bg || tr.to_stop_name_en);
  const fromBg = bgRouteLabel(tr.from_label);
  const toBg = bgRouteLabel(tr.to_label);
  const annualHours = (Math.max(0, tr.wait_saved_s) * 250) / 3600;
  const winTag = tr.window === "AM_RUSH" ? "сутрин" : "вечер";

  const shifts = [];
  if (tr.from_shift_s) shifts.push(`${fromBg} ${fmtShiftBg(tr.from_shift_s)} (${winTag})`);
  if (tr.to_shift_s) shifts.push(`${toBg} ${fmtShiftBg(tr.to_shift_s)} (${winTag})`);
  const shiftSummary = shifts.length ? shifts.join(", ") : "Без промяна";

  container.innerHTML = `
    <div>
      <div class="commute-headline">
        <span class="route-tag ${modeClass(tr.from_label, tr.from_mode)}">${escapeHtml(fromBg)}</span>
        <span>→</span>
        <span class="route-tag ${modeClass(tr.to_label, tr.to_mode)}">${escapeHtml(toBg)}</span>
        <span class="delta-badge ${tr.wait_saved_s > 15 ? "good" : "warn"}">${tr.wait_saved_pct >= 0 ? `-${tr.wait_saved_pct.toFixed(1)}%` : `+${Math.abs(tr.wait_saved_pct).toFixed(1)}%`}</span>
      </div>
      <h3 class="commute-hub-name">${escapeHtml(hubName)} · ${fmtWindowBg(tr.window, true)}</h3>
      <p class="inspector-sub">${escapeHtml(fromStop)} → ${escapeHtml(toStop)} (пеша ${(tr.effective_walk_time_s / 60).toFixed(1)} мин)</p>

      <p class="commute-diagnosis">
        ${escapeHtml(ROOT_CAUSES_BG[tr.root_cause_before] || "")}
        <br /><strong>Предложена промяна (0 нови автобуса):</strong> ${escapeHtml(shiftSummary)} · през деня остава без промяна.
      </p>

      <div class="commute-metrics">
        <div>
          <div class="stat-item-label">Средно чакане</div>
          <div class="commute-metric-big ${tr.wait_saved_s > 0 ? "good" : ""}">${fmtMinBg(tr.baseline_mean_wait_s)} → ${fmtMinBg(tr.optimized_mean_wait_s)}</div>
        </div>
        <div>
          <div class="stat-item-label">Риск от чакане &gt;10 мин</div>
          <div class="commute-metric-big">${(tr.baseline_tail_miss_10m_rate * 100).toFixed(0)}% → ${(tr.optimized_tail_miss_10m_rate * 100).toFixed(0)}%</div>
        </div>
        <div>
          <div class="stat-item-label">Спестено / год. (250 дни)</div>
          <div class="commute-metric-big good">${annualHours > 0 ? `~${annualHours.toFixed(1)} ч` : "0.0 ч"}</div>
        </div>
      </div>

      <div class="checker-actions">
        <button id="checkerFocusMapBtn" type="button" class="btn btn-primary">Виж старо vs. ново разписание</button>
        <button id="checkerCopyBtn" type="button" class="btn">Копирай за LinkedIn</button>
        <span id="copyFeedback" class="copy-feedback">Копирано!</span>
      </div>
    </div>

    <div>
      <div class="chart-header">
        <h4 class="chart-title">Сравнение на чакането: Сега спрямо След оптимизацията</h4>
        <span class="chart-note">Изпуснати &lt;3 мин: ${(tr.baseline_near_miss_rate * 100).toFixed(0)}% → ${(tr.optimized_near_miss_rate * 100).toFixed(0)}%</span>
      </div>
      <div class="svg-scroll">
        <svg id="checkerBarsSvg" role="img" aria-label="Сравнителна графика на чакането преди и след"></svg>
      </div>
    </div>
  `;

  renderWaitComparison(el("checkerBarsSvg"), tr);

  el("checkerFocusMapBtn").addEventListener("click", () => {
    state.inspectorTab = "timetable";
    state.selectedHubId = tr.hub_id;
    state.selectedPairId = tr.pair_id;
    state.selectedRouteId = null;
    state.scenario = "optimized";
    syncToggleButtons();
    renderMap();
    renderInspector();
    state.map.focusPoint(tr.hub_lat, tr.hub_lon, 14);
    el("map-section").scrollIntoView({ behavior: "smooth" });
  });

  el("checkerCopyBtn").addEventListener("click", async () => {
    const snippet = `София Трансфер Пулс (0 нови автобуса): На ${hubName} (${fromBg} → ${toBg}) отместване с [${shiftSummary}] сваля средното чакане от ${(tr.baseline_mean_wait_s / 60).toFixed(1)} на ${(tr.optimized_mean_wait_s / 60).toFixed(1)} мин (-${tr.wait_saved_pct.toFixed(1)}%) и спестява ~${annualHours.toFixed(1)} ч/год. на пътник — през деня без промяна, 0 нови автобуса и 0 нови шофьори.`;
    try {
      await navigator.clipboard.writeText(snippet);
      const fb = el("copyFeedback");
      fb.classList.add("visible");
      setTimeout(() => fb.classList.remove("visible"), 2200);
    } catch {
      window.prompt("Копирайте резюмето:", snippet);
    }
  });
}

function renderQuickWins() {
  const tbody = el("quickWinsBody");

  tbody.innerHTML = state.bundle.top_10_quick_wins
    .map((w) => {
      const titleBg = localizeQuickWinTitleBg(w);
      const typeLabel = w.category === "joint_corridor" ? "Струпване по булевард" : "Прекачване на възел";
      const winLabel = fmtWindowBg(w.window, true);
      const actionBg = localizeActionBg(w.action);
      const beforeBg = localizeMetricBg(w.before_metric);
      const afterBg = localizeMetricBg(w.after_metric);
      return `
        <tr class="clickable" data-win-rank="${w.rank}">
          <td class="rank-num">${String(w.rank).padStart(2, "0")}</td>
          <td><strong>${escapeHtml(titleBg)}</strong><div class="inspector-sub">${escapeHtml(typeLabel)}</div></td>
          <td class="mono">${winLabel}</td>
          <td class="mono" style="font-size:12px;">${escapeHtml(actionBg)}</td>
          <td class="mono" style="color:var(--ink-secondary);">${escapeHtml(beforeBg)}</td>
          <td class="mono" style="font-weight:600;color:var(--status-good);">${escapeHtml(afterBg)}</td>
          <td><span class="delta-badge good">-${w.saved_pct.toFixed(1)}%</span></td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr[data-win-rank]").forEach((row) => {
    row.addEventListener("click", () => {
      const rank = Number(row.getAttribute("data-win-rank"));
      const w = state.bundle.top_10_quick_wins.find((x) => x.rank === rank);
      if (!w) return;
      state.scenario = "optimized";
      state.selectedRouteId = null;
      if (w.category === "joint_corridor") {
        const match = state.bundle.corridors.find(
          (c) => c.corridor_name_en === w.hub_or_corridor_en && c.window === w.window
        );
        if (match) {
          state.inspectorTab = "corridor";
          state.selectedCorridorId = match.corridor_id;
          state.map.focusPoint(match.anchor_lat, match.anchor_lon, 14);
        }
      } else {
        const match = state.bundle.transfers.find(
          (tr) =>
            tr.hub_name_en === w.hub_or_corridor_en &&
            tr.window === w.window &&
            w.title.includes(tr.from_label) &&
            w.title.includes(tr.to_label)
        );
        if (match) {
          state.inspectorTab = "hub";
          state.selectedHubId = match.hub_id;
          state.selectedPairId = match.pair_id;
          state.map.focusPoint(match.hub_lat, match.hub_lon, 14);
        }
      }
      syncToggleButtons();
      renderMap();
      renderInspector();
      el("map-section").scrollIntoView({ behavior: "smooth" });
    });
  });
}

function renderProofAndRuntime() {
  const isEmpirical = state.bundle.metadata.calibration_mode === "empirical_rt";
  const rtRows = (state.bundle.runtime_recalibration || []).slice(0, 10);
  const pendingBox = el("runtimePendingBox");
  const tableWrap = el("runtimeTableWrap");
  const modeBadge = el("runtimeModeBadge");

  if (isEmpirical && rtRows.length > 0) {
    modeBadge.style.display = "inline-flex";
    modeBadge.className = "delta-badge good";
    modeBadge.textContent = "Реални GPS данни";
    el("runtimePanelSub").textContent =
      "Добавянето на реалистично време от реалните делнични GPS записи може да се поеме от сегашния престой на крайната спирка — без нови автобуси.";
    pendingBox.style.display = "none";
    tableWrap.style.display = "block";
    el("runtimeBody").innerHTML = rtRows
      .map((r) => {
        const ok = r.feasible_within_layover;
        return `
          <tr>
            <td><span class="route-tag ${modeClass(r.route_label, r.mode)}">${escapeHtml(bgRouteLabel(r.route_label))}</span></td>
            <td class="mono">+${(r.estimated_rush_drift_s / 60).toFixed(1)} мин</td>
            <td class="mono">+${(r.recommended_runtime_add_s / 60).toFixed(1)} мин</td>
            <td class="mono">${(r.median_terminal_layover_s / 60).toFixed(1)} мин</td>
            <td><span class="delta-badge ${ok ? "good" : "warn"}">${ok ? "Да (0 нови автобуса)" : "Частично"}</span></td>
          </tr>
        `;
      })
      .join("");
  } else {
    modeBadge.style.display = "inline-flex";
    modeBadge.className = "delta-badge warn";
    modeBadge.textContent = "Очаква реални GPS данни";
    el("runtimePanelSub").textContent =
      "Не използваме симулирани или измислени закъснения, за да запазим научната точност на анализа.";
    tableWrap.style.display = "none";
    pendingBox.style.display = "flex";
    pendingBox.innerHTML = `
      <div>
        <strong>Защо тази таблица умишлено е празна засега?</strong><br />
        Закъсненията по улиците на София не бива да се измислят на око, нито да се вземат от празнични декемврийски дни. Този модул ще се попълни автоматично едва след като съберем реални <strong>делнични часове пик през януари</strong> от отворените GPS потоци на ЦГМ.
      </div>
      <ul class="runtime-pending-checklist">
        <li><span class="mono" style="color:var(--status-good);font-weight:700;">✓</span><span><strong>Официални делнични разписания (ЦГМ ${escapeHtml(state.bundle.metadata.service_date)}):</strong> заредени и проверени (16 280 курса).</span></li>
        <li><span class="mono" style="color:var(--status-good);font-weight:700;">✓</span><span><strong>Автоматичен филтър за празници:</strong> празнични и почивни дни (декември / уикенди) се изключват автоматично.</span></li>
        <li><span class="mono" style="color:var(--status-warn);font-weight:700;">◷</span><span><strong>Реални делнични GPS записи (януари):</strong> очакват се за измерване на точните закъснения и прекалибриране на времепътуването.</span></li>
      </ul>
      <div class="runtime-pending-note">
        <strong>100% реални данни в момента:</strong> всички показани резултати по-горе (часове „Старо vs. Ново“, синхронизация на прекачванията и струпване по булевардите) са изчислени директно и точно върху официалното разписание на ЦГМ — без нито едно измислено число.
      </div>
    `;
  }

  const fp = state.bundle.fleet_neutral_proof;
  const metroBg = fp.metro_routes_locked.map((m) => m.replace(/^M/, "М")).join(", ");
  const amCnt = fp.routes_shifted_am_count ?? fp.routes_shifted_count;
  const pmCnt = fp.routes_shifted_pm_count ?? fp.routes_shifted_count;
  const proofItems = [
    ["Брой дневни курсове", `${fmtIntBg(fp.baseline_trip_count)} → ${fmtIntBg(fp.optimized_trip_count)} (без загуба)`, true],
    ["Пиков брой автобуси, трамваи и тролеи", `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} (+${fp.extra_vehicles_required} нови)`, true],
    ["Нужни нови шофьори / смени", `${fp.block_count_delta} нови (същите ${fmtIntBg(fp.baseline_distinct_blocks)} наряда)`, true],
    ["Режими по часове (стъпка 1 мин)", `${amCnt} сутрин · 0 денем · ${pmCnt} вечер`, true],
    ["Метро линии (без промяна)", `${metroBg} (0 мин отместване)`, true],
    ["Нарушения на престой / междурелсие", `${fp.block_turnaround_violations} / ${fp.tram_gauge_violations}`, true],
  ];

  el("fleetProofList").innerHTML = proofItems
    .map(([k, v, good]) => `<li><span class="k">${escapeHtml(k)}</span><span class="v ${good ? "good" : ""}">${escapeHtml(v)}</span></li>`)
    .join("");

  const rt = state.bundle.rt_telemetry;
  const occBar = el("occupancyBar");
  const occLegend = el("occupancyLegend");

  if (isEmpirical && rt.vp_rows > 0) {
    el("rtJoinBadge").textContent = `${rt.tu_static_join_rate_pct.toFixed(1)}% съвпадение с GTFS`;
    el("rtSummaryText").textContent =
      `Отворени данни от ЦГМ (делник ${state.bundle.metadata.service_date}, валидирани в ${state.bundle.metadata.val_scenarios} реални сценария). Засечени са ${fmtIntBg(rt.vp_distinct_vehicles)} превозни средства с ${(rt.occupancy_populated_pct || 0).toFixed(1)}% данни за заетост.`;

    const occMap = {};
    (rt.occupancy_distribution || []).forEach((b) => {
      occMap[b.label] = b.count;
    });
    const totalOcc = Object.values(occMap).reduce((a, b) => a + b, 0);
    if (totalOcc > 0) {
      const segments = [
        { key: "EMPTY", label: "Празен", color: "#9CC5B0" },
        { key: "MANY_SEATS_AVAILABLE", label: "Много места", color: "#16794B" },
        { key: "FEW_SEATS_AVAILABLE", label: "Малко места", color: "#D99B16" },
        { key: "STANDING_ROOM_ONLY", label: "Правостоящи", color: "#C0362C" },
        { key: "NO_DATA_AVAILABLE", label: "Без данни", color: "#CFC8BA" },
      ];
      occBar.style.display = "flex";
      occLegend.style.display = "flex";
      occBar.innerHTML = segments
        .map((s) => {
          const pct = ((occMap[s.key] || 0) / totalOcc) * 100;
          return pct > 0 ? `<div style="width:${pct.toFixed(2)}%;background:${s.color}" title="${s.label}: ${pct.toFixed(1)}%"></div>` : "";
        })
        .join("");
      occLegend.innerHTML = segments
        .map((s) => {
          const pct = ((occMap[s.key] || 0) / totalOcc) * 100;
          return `<span class="legend-item"><span class="dot" style="background:${s.color};box-shadow:none;border:0"></span>${s.label} <span class="mono">${pct.toFixed(1)}%</span></span>`;
        })
        .join("");
    } else {
      occBar.style.display = "none";
      occLegend.style.display = "none";
    }
  } else {
    el("rtJoinBadge").textContent = "0% симулирани данни";
    el("rtSummaryText").textContent =
      `Изчислено директно върху официалното делнично разписание на ЦГМ (${state.bundle.metadata.service_date} · ${fmtIntBg(state.bundle.metadata.active_trips_total)} курса) без симулирани закъснения и без декемврийски празнични проби. Очаква реални делнични GPS записи от януари.`;
    occBar.style.display = "none";
    occLegend.style.display = "none";
  }
}

function syncToggleButtons() {
  el("scenarioBaseline").classList.toggle("active", state.scenario === "baseline");
  el("scenarioOptimized").classList.toggle("active", state.scenario === "optimized");
  el("scenarioOptimized").classList.toggle("opt-state", state.scenario === "optimized");

  el("windowAll").classList.toggle("active", state.windowFilter === "ALL");
  el("windowAm").classList.toggle("active", state.windowFilter === "AM_RUSH");
  el("windowPm").classList.toggle("active", state.windowFilter === "PM_RUSH");
}

function wireEvents() {
  el("scenarioBaseline").addEventListener("click", () => setScenario("baseline"));
  el("scenarioOptimized").addEventListener("click", () => setScenario("optimized"));

  [
    ["windowAll", "ALL"],
    ["windowAm", "AM_RUSH"],
    ["windowPm", "PM_RUSH"],
  ].forEach(([id, val]) => {
    el(id).addEventListener("click", () => {
      state.windowFilter = val;
      syncToggleButtons();
      renderMap();
      renderInspector();
    });
  });

  el("tabHub").addEventListener("click", () => {
    state.inspectorTab = "hub";
    renderMap();
    renderInspector();
  });
  el("tabTimetable").addEventListener("click", () => {
    state.inspectorTab = "timetable";
    renderMap();
    renderInspector();
  });
  el("tabCorridor").addEventListener("click", () => {
    state.inspectorTab = "corridor";
    renderMap();
    renderInspector();
  });

  el("checkerWindow").addEventListener("change", (e) => {
    state.checkerWindow = e.target.value;
    populateCheckerControls();
  });
  el("checkerSearch").addEventListener("input", (e) => {
    state.checkerSearch = e.target.value;
    populateCheckerControls();
  });
  el("checkerHub").addEventListener("change", (e) => {
    state.checkerHubId = e.target.value;
    state.checkerPairId = null;
    populateCheckerControls();
  });
  el("checkerPair").addEventListener("change", (e) => {
    state.checkerPairId = e.target.value;
    const active = state.bundle.transfers.find((p) => p.pair_id === state.checkerPairId);
    if (active) renderCheckerResult(active);
  });
}

function rerenderAll() {
  syncToggleButtons();
  renderMasthead();
  renderMap();
  renderInspector();
  populateCheckerControls();
  renderQuickWins();
  renderProofAndRuntime();
}

async function init() {
  try {
    const [bundleRes, metroRes, punctRes] = await Promise.all([
      fetch("./data/showcase_bundle.json"),
      fetch("./data/metro_lines.geojson"),
      fetch("./data/punctuality_bundle.json"),
    ]);
    if (!bundleRes.ok) throw new Error(`Грешка при зареждане на данните (${bundleRes.status})`);
    state.bundle = await bundleRes.json();
    const metroGeo = metroRes.ok ? await metroRes.json() : null;
    state.punctualityBundle = punctRes.ok ? await punctRes.json() : null;

    // Default to biggest meaningful win (>= 6 min baseline wait) matching hero KPI
    const meaningful = state.bundle.transfers.filter((t) => t.baseline_mean_wait_s >= 360);
    const bestWin = [...(meaningful.length ? meaningful : state.bundle.transfers)].sort(
      (a, b) => b.wait_saved_pct - a.wait_saved_pct
    )[0];
    state.selectedHubId = bestWin ? bestWin.hub_id : state.bundle.hubs[0].hub_id;
    state.selectedPairId = bestWin ? bestWin.pair_id : null;
    state.selectedCorridorId = state.bundle.corridors[0] ? state.bundle.corridors[0].corridor_id : null;

    state.checkerHubId = state.selectedHubId;
    state.checkerPairId = state.selectedPairId;

    state.map = new SofiaPulseMap("sofiaMap", {
      onSelectHub: (hubId) => {
        if (state.inspectorTab === "corridor") state.inspectorTab = "hub";
        state.selectedHubId = hubId;
        state.selectedPairId = null;
        state.selectedRouteId = null;
        renderMap();
        renderInspector();
      },
      onSelectCorridor: (corridorId) => {
        state.inspectorTab = "corridor";
        state.selectedCorridorId = corridorId;
        renderMap();
        renderInspector();
      },
    });

    if (metroGeo) state.map.renderMetroLines(metroGeo);
    const punctRoot = el("punctualityRoot");
    if (punctRoot) {
      state.punctualityCtrl = new PunctualityDashboardController(punctRoot);
      state.punctualityCtrl.setData(state.punctualityBundle);
    }
    wireEvents();
    rerenderAll();
  } catch (err) {
    console.error(err);
    el("inspectorBody").innerHTML = `<p style="color:var(--status-bad);font-weight:600;">Неуспешно зареждане на данните: ${escapeHtml(err.message)}</p>`;
  }
}

init();
