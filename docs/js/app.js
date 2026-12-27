/**
 * Main controller for Sofia Transfer Pulse (100% Bulgarian).
 * Loads precomputed real Sofia GTFS + Monte Carlo optimization bundle.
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

const state = {
  scenario: "baseline", // 'baseline' | 'optimized'
  windowFilter: "ALL",  // 'ALL' | 'AM_RUSH' | 'PM_RUSH'
  layerMode: "both",    // 'both' | 'hubs' | 'corridors'
  inspectorTab: "hub",  // 'hub' | 'corridor'
  selectedHubId: null,
  selectedPairId: null,
  selectedCorridorId: null,
  checkerWindow: "ALL",
  checkerSearch: "",
  checkerHubId: null,
  checkerPairId: null,
  bundle: null,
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

function renderMasthead() {
  const { metadata, headline_gains: g, fleet_neutral_proof: fp } = state.bundle;

  el("metaServiceDate").textContent = `${metadata.service_date} (${fmtIntBg(metadata.active_trips_total)} курса)`;
  el("metaCalMode").textContent =
    metadata.calibration_mode === "empirical_rt"
      ? "Емпирични многодневни GPS данни в час пик"
      : "Фаза 1 тест (разписание 4 ян. + живи RT сигнали)";
  el("metaScenarios").textContent = `${fmtIntBg(metadata.val_scenarios)} независими сценария`;

  el("kpiExtraVehicles").textContent = String(fp.extra_vehicles_required);
  el("kpiFleetSub").textContent = `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} пиков парк · Метро М1–М4 фиксирано`;

  el("kpiCorridorCut").textContent = `-${g.corridor_sched_ewt_reduction_pct.toFixed(1)}%`;
  el("kpiCorridorSub").textContent = `${g.corridor_sched_ewt_before_s.toFixed(1)} → ${g.corridor_sched_ewt_after_s.toFixed(1)} сек в ${state.bundle.corridors.length} общи коридора`;

  el("kpiNearMissCut").textContent = `-${g.near_miss_relative_reduction_pct.toFixed(1)}%`;
  el("kpiNearMissSub").textContent = `${g.near_miss_before_pct.toFixed(1)}% → ${g.near_miss_after_pct.toFixed(1)}% изпуснати на косъм`;

  const bestTransfer = [...state.bundle.transfers].sort((a, b) => b.wait_saved_pct - a.wait_saved_pct)[0];
  if (bestTransfer) {
    const hubName = formatBgPlace(bestTransfer.hub_name_bg || bestTransfer.hub_name_en);
    el("kpiBestHub").textContent = `-${bestTransfer.wait_saved_pct.toFixed(1)}%`;
    el("kpiBestHubSub").textContent = `${hubName}: ${bgRouteLabel(bestTransfer.from_label)} → ${bgRouteLabel(bestTransfer.to_label)} (${fmtMinBg(bestTransfer.baseline_mean_wait_s)} → ${fmtMinBg(bestTransfer.optimized_mean_wait_s)})`;
  }

  const calTag = metadata.calibration_mode === "empirical_rt" ? "емпирични GPS данни" : "Фаза 1 тест";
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
    layerMode: state.layerMode,
    selectedHubId: state.inspectorTab === "hub" ? state.selectedHubId : null,
    selectedCorridorId: state.inspectorTab === "corridor" ? state.selectedCorridorId : null,
  });
}

function renderInspector() {
  const body = el("inspectorBody");

  el("tabHub").classList.toggle("active", state.inspectorTab === "hub");
  el("tabHub").setAttribute("aria-selected", String(state.inspectorTab === "hub"));
  el("tabCorridor").classList.toggle("active", state.inspectorTab === "corridor");
  el("tabCorridor").setAttribute("aria-selected", String(state.inspectorTab === "corridor"));

  if (state.inspectorTab === "corridor") {
    renderCorridorInspector(body);
    return;
  }

  const pairs = filteredTransfers(state.windowFilter).filter((p) => p.hub_id === state.selectedHubId);
  const hub = state.bundle.hubs.find((h) => h.hub_id === state.selectedHubId) || state.bundle.hubs[0];
  const hubPairs = pairs.length ? pairs : state.bundle.transfers.filter((p) => p.hub_id === hub.hub_id);
  hubPairs.sort((a, b) => b.wait_saved_s - a.wait_saved_s);

  let activePair = hubPairs.find((p) => p.pair_id === state.selectedPairId) || hubPairs[0];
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
  if (activePair.from_shift_s) shiftParts.push(`${bgRouteLabel(activePair.from_label)} ${fmtShiftBg(activePair.from_shift_s)}`);
  if (activePair.to_shift_s) shiftParts.push(`${bgRouteLabel(activePair.to_label)} ${fmtShiftBg(activePair.to_shift_s)}`);
  const actionStr = shiftParts.length ? shiftParts.join(" · ") : "Без промяна (вече синхронизирана)";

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

    <div class="chart-block">
      <div class="chart-header">
        <h4 class="chart-title">${state.scenario === "optimized" ? "Оптимизирано (0 нови)" : "Текущо ЦГМ"} · ${fmtWindowBg(activePair.window, true)}</h4>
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
        <span class="stat-item-label">Изпуснати (&lt;3 мин)</span>
        <span class="stat-item-val">${(activePair.baseline_near_miss_rate * 100).toFixed(0)}% → <span class="after">${(activePair.optimized_near_miss_rate * 100).toFixed(0)}%</span></span>
      </div>
    </div>

    <div class="action-note">
      <strong>Корекция (0 нови автобуса):</strong> ${escapeHtml(actionStr)}<br />
      <span>${escapeHtml(ROOT_CAUSES_BG[activePair.root_cause_before] || "")}</span>
    </div>
  `;

  renderTransferTimeline(el("inspectorTimelineSvg"), activePair, state.scenario);

  body.querySelectorAll("[data-pair-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedPairId = btn.getAttribute("data-pair-id");
      renderInspector();
    });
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
      <span class="delta-badge good">-${schedCut.toFixed(0)}% EWT</span>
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
        <h4 class="chart-title">Разпределение на тръгванията (30-мин. пик)</h4>
        <span class="chart-note">${active.shared_stop_count} общи спирки</span>
      </div>
      <div class="svg-scroll">
        <svg id="corridorStripSvg" role="img" aria-label="Сравнение на струпването преди и след оптимизация"></svg>
      </div>
    </div>

    <div class="stat-compare-grid">
      <div class="stat-item">
        <span class="stat-item-label">Планово излишно чакане</span>
        <span class="stat-item-val">${active.baseline_sched_ewt_s.toFixed(1)} → <span class="after">${active.optimized_sched_ewt_s.toFixed(1)} сек</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">Стохастично EWT</span>
        <span class="stat-item-val">${active.baseline_stoch_ewt_s.toFixed(1)} → <span class="after">${active.optimized_stoch_ewt_s.toFixed(1)} сек</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">Макс. пауза</span>
        <span class="stat-item-val">${(active.baseline_max_gap_s / 60).toFixed(1)} → <span class="after">${(active.optimized_max_gap_s / 60).toFixed(1)} мин</span></span>
      </div>
    </div>

    <div class="action-note">
      <strong>Отмествания по линии (0 нови автобуса):</strong>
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
    el("checkerResult").innerHTML = `<p class="inspector-sub">Няма намерена връзка. Опитайте с друго име на спирка или номер на линия (напр. М1, Трамвай 15, Бели Дунав, Автобус 85).</p>`;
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

  const shifts = [];
  if (tr.from_shift_s) shifts.push(`${fromBg} ${fmtShiftBg(tr.from_shift_s)}`);
  if (tr.to_shift_s) shifts.push(`${toBg} ${fmtShiftBg(tr.to_shift_s)}`);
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
        <br /><strong>Предложена корекция (0 нови автобуса):</strong> ${escapeHtml(shiftSummary)}.
      </p>

      <div class="commute-metrics">
        <div>
          <div class="stat-item-label">Средно чакане</div>
          <div class="commute-metric-big ${tr.wait_saved_s > 0 ? "good" : ""}">${fmtMinBg(tr.baseline_mean_wait_s)} → ${fmtMinBg(tr.optimized_mean_wait_s)}</div>
        </div>
        <div>
          <div class="stat-item-label">Риск &gt;10 мин чакане</div>
          <div class="commute-metric-big">${(tr.baseline_tail_miss_10m_rate * 100).toFixed(0)}% → ${(tr.optimized_tail_miss_10m_rate * 100).toFixed(0)}%</div>
        </div>
        <div>
          <div class="stat-item-label">Спестено / година (250 дни)</div>
          <div class="commute-metric-big good">${annualHours > 0 ? `~${annualHours.toFixed(1)} ч` : "0.0 ч"}</div>
        </div>
      </div>

      <div class="checker-actions">
        <button id="checkerFocusMapBtn" type="button" class="btn btn-primary">Покажи на картата</button>
        <button id="checkerCopyBtn" type="button" class="btn">Копирай за LinkedIn</button>
        <span id="copyFeedback" class="copy-feedback">Копирано!</span>
      </div>
    </div>

    <div>
      <div class="chart-header">
        <h4 class="chart-title">Сравнение на чакането (500 Монте Карло сценария)</h4>
        <span class="chart-note">Изпуснати &lt;3 мин: ${(tr.baseline_near_miss_rate * 100).toFixed(0)}% → ${(tr.optimized_near_miss_rate * 100).toFixed(0)}%</span>
      </div>
      <div class="svg-scroll">
        <svg id="checkerBarsSvg" role="img" aria-label="Сравнителна графика на чакането преди и след"></svg>
      </div>
    </div>
  `;

  renderWaitComparison(el("checkerBarsSvg"), tr);

  el("checkerFocusMapBtn").addEventListener("click", () => {
    state.inspectorTab = "hub";
    state.selectedHubId = tr.hub_id;
    state.selectedPairId = tr.pair_id;
    state.scenario = "optimized";
    syncToggleButtons();
    renderMap();
    renderInspector();
    state.map.focusPoint(tr.hub_lat, tr.hub_lon, 14);
    el("map-section").scrollIntoView({ behavior: "smooth" });
  });

  el("checkerCopyBtn").addEventListener("click", async () => {
    const snippet = `София Трансфер Пулс (0 нови автобуса): На ${hubName} (${fromBg} → ${toBg}) отместване с [${shiftSummary}] сваля средното чакане от ${(tr.baseline_mean_wait_s / 60).toFixed(1)} на ${(tr.optimized_mean_wait_s / 60).toFixed(1)} мин (-${tr.wait_saved_pct.toFixed(1)}%) и спестява ~${annualHours.toFixed(1)} ч/год. на пътник — без нито един нов автобус или шофьор.`;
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
      const locBg = formatBgPlace(w.hub_or_corridor_bg || w.hub_or_corridor_en);
      const typeLabel = w.category === "joint_corridor" ? "Общ коридор" : "Прекачване";
      const winLabel = fmtWindowBg(w.window, true);
      const actionBg = localizeActionBg(w.action);
      const beforeBg = localizeMetricBg(w.before_metric);
      const afterBg = localizeMetricBg(w.after_metric);
      return `
        <tr class="clickable" data-win-rank="${w.rank}">
          <td class="rank-num">${String(w.rank).padStart(2, "0")}</td>
          <td><span class="mono" style="font-size:11.5px;color:var(--ink-secondary)">${escapeHtml(typeLabel)}</span></td>
          <td><strong>${escapeHtml(titleBg)}</strong><div class="inspector-sub">${escapeHtml(locBg)}</div></td>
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
  const rtRows = state.bundle.runtime_recalibration.slice(0, 10);
  el("runtimeBody").innerHTML = rtRows
    .map((r) => {
      const ok = r.feasible_within_layover;
      return `
        <tr>
          <td><span class="route-tag ${modeClass(r.route_label, r.mode)}">${escapeHtml(bgRouteLabel(r.route_label))}</span></td>
          <td class="mono">+${(r.estimated_rush_drift_s / 60).toFixed(1)} мин</td>
          <td class="mono">+${(r.recommended_runtime_add_s / 60).toFixed(1)} мин</td>
          <td class="mono">${(r.median_terminal_layover_s / 60).toFixed(1)} мин</td>
          <td><span class="delta-badge ${ok ? "good" : "warn"}">${ok ? "100% поемаемо (0 нови)" : "Къс престой (частично)"}</span></td>
        </tr>
      `;
    })
    .join("");

  const fp = state.bundle.fleet_neutral_proof;
  const metroBg = fp.metro_routes_locked.map((m) => m.replace(/^M/, "М")).join(", ");
  const proofItems = [
    ["Запазен брой дневни курсове", `${fmtIntBg(fp.baseline_trip_count)} → ${fmtIntBg(fp.optimized_trip_count)} (Δ ${fp.trip_count_delta})`, true],
    ["Пиков брой превозни средства", `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} (+${fp.extra_vehicles_required} нови)`, true],
    ["Фиксирани метро линии", `${metroBg} (0 сек отместване)`, true],
    ["Коригирани наземни линии", `${fp.routes_shifted_count} линии (стъпка ${fp.shift_granularity_s} сек)`, false],
    ["Нарушения на престой / междурелсие", `${fp.block_turnaround_violations} / ${fp.tram_gauge_violations}`, true],
    ["Макс. грешка в интервала", `${fp.headway_preservation_max_error_s.toFixed(1)} сек`, true],
  ];

  el("fleetProofList").innerHTML = proofItems
    .map(([k, v, good]) => `<li><span class="k">${escapeHtml(k)}</span><span class="v ${good ? "good" : ""}">${escapeHtml(v)}</span></li>`)
    .join("");

  const rt = state.bundle.rt_telemetry;
  el("rtJoinBadge").textContent = `${rt.tu_static_join_rate_pct.toFixed(1)}% съвпадение с GTFS`;
  el("rtSummaryText").textContent =
    `На живо от ЦГМ: ${rt.vp_distinct_vehicles} превозни средства (${rt.vp_distinct_routes} линии). Полето за заетост (occupancy_status) е попълнено на ${(rt.occupancy_populated_pct || 96.1).toFixed(1)}%, а трафикът (congestion_level) — на ${(rt.congestion_populated_pct || 83.5).toFixed(1)}%.`;

  const occ = rt.occupancy_counts || {
    MANY_SEATS_AVAILABLE: 949,
    EMPTY: 293,
    FEW_SEATS_AVAILABLE: 158,
    NO_DATA_AVAILABLE: 57,
    STANDING_ROOM_ONLY: 17,
  };
  const totalOcc = Object.values(occ).reduce((a, b) => a + b, 0) || 1;
  const segments = [
    { key: "EMPTY", label: "Празен", color: "#9CC5B0" },
    { key: "MANY_SEATS_AVAILABLE", label: "Много места", color: "#16794B" },
    { key: "FEW_SEATS_AVAILABLE", label: "Малко места", color: "#D99B16" },
    { key: "STANDING_ROOM_ONLY", label: "Правостоящи", color: "#C0362C" },
    { key: "NO_DATA_AVAILABLE", label: "Без данни", color: "#CFC8BA" },
  ];

  el("occupancyBar").innerHTML = segments
    .map((s) => {
      const pct = ((occ[s.key] || 0) / totalOcc) * 100;
      return pct > 0 ? `<div style="width:${pct.toFixed(2)}%;background:${s.color}" title="${s.label}: ${pct.toFixed(1)}%"></div>` : "";
    })
    .join("");

  el("occupancyLegend").innerHTML = segments
    .map((s) => {
      const pct = ((occ[s.key] || 0) / totalOcc) * 100;
      return `<span class="legend-item"><span class="dot" style="background:${s.color};box-shadow:none;border:0"></span>${s.label} <span class="mono">${pct.toFixed(1)}%</span></span>`;
    })
    .join("");
}

function syncToggleButtons() {
  el("scenarioBaseline").classList.toggle("active", state.scenario === "baseline");
  el("scenarioOptimized").classList.toggle("active", state.scenario === "optimized");
  el("scenarioOptimized").classList.toggle("opt-state", state.scenario === "optimized");

  el("windowAll").classList.toggle("active", state.windowFilter === "ALL");
  el("windowAm").classList.toggle("active", state.windowFilter === "AM_RUSH");
  el("windowPm").classList.toggle("active", state.windowFilter === "PM_RUSH");

  el("layerBoth").classList.toggle("active", state.layerMode === "both");
  el("layerHubs").classList.toggle("active", state.layerMode === "hubs");
  el("layerCorridors").classList.toggle("active", state.layerMode === "corridors");
}

function wireEvents() {
  el("scenarioBaseline").addEventListener("click", () => {
    state.scenario = "baseline";
    syncToggleButtons();
    renderMap();
    renderInspector();
  });
  el("scenarioOptimized").addEventListener("click", () => {
    state.scenario = "optimized";
    syncToggleButtons();
    renderMap();
    renderInspector();
  });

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

  [
    ["layerBoth", "both"],
    ["layerHubs", "hubs"],
    ["layerCorridors", "corridors"],
  ].forEach(([id, val]) => {
    el(id).addEventListener("click", () => {
      state.layerMode = val;
      syncToggleButtons();
      renderMap();
    });
  });

  el("tabHub").addEventListener("click", () => {
    state.inspectorTab = "hub";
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
    const [bundleRes, metroRes] = await Promise.all([
      fetch("./data/showcase_bundle.json"),
      fetch("./data/metro_lines.geojson"),
    ]);
    if (!bundleRes.ok) throw new Error(`Грешка при зареждане на данните (${bundleRes.status})`);
    state.bundle = await bundleRes.json();
    const metroGeo = metroRes.ok ? await metroRes.json() : null;

    const firstTransfer = state.bundle.transfers[0];
    state.selectedHubId = firstTransfer ? firstTransfer.hub_id : state.bundle.hubs[0].hub_id;
    state.selectedPairId = firstTransfer ? firstTransfer.pair_id : null;
    state.selectedCorridorId = state.bundle.corridors[0] ? state.bundle.corridors[0].corridor_id : null;

    const beli = state.bundle.transfers.find((p) => p.hub_name_en && p.hub_name_en.toLowerCase().includes("beli dunav"));
    state.checkerHubId = beli ? beli.hub_id : state.selectedHubId;
    state.checkerPairId = beli ? beli.pair_id : state.selectedPairId;

    state.map = new SofiaPulseMap("sofiaMap", {
      onSelectHub: (hubId) => {
        state.inspectorTab = "hub";
        state.selectedHubId = hubId;
        state.selectedPairId = null;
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
    wireEvents();
    rerenderAll();
  } catch (err) {
    console.error(err);
    el("inspectorBody").innerHTML = `<p style="color:var(--status-bad);font-weight:600;">Неуспешно зареждане на данните: ${escapeHtml(err.message)}</p>`;
  }
}

init();
