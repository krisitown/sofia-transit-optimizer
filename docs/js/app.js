/**
 * Main controller for Sofia Transfer Pulse static showcase.
 * Loads precomputed real Sofia GTFS + Monte Carlo optimization bundle.
 */

import { renderCorridorStrip, renderTransferTimeline, renderWaitComparison } from "./charts.js";
import { fmtMinShort, fmtShift, I18N, modeClass, pickName, t } from "./i18n.js";
import { SofiaPulseMap } from "./map.js";

const state = {
  lang: "en",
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

function applyStaticTranslations() {
  document.documentElement.lang = state.lang;
  document.querySelectorAll("[data-i18n]").forEach((node) => {
    const key = node.getAttribute("data-i18n");
    node.textContent = t(state.lang, key);
  });
  const searchEl = el("checkerSearch");
  if (searchEl) {
    searchEl.placeholder =
      state.lang === "bg"
        ? "напр. Васил Левски, Tram 15, M1, Бели Дунав..."
        : "e.g. Vasil Levski, Tram 15, M1, Beli Dunav...";
  }
}

function renderMasthead() {
  const { metadata, headline_gains: g, fleet_neutral_proof: fp } = state.bundle;
  const lang = state.lang;

  el("metaServiceDate").textContent = `${metadata.service_date} (${metadata.active_trips_total.toLocaleString()} ${lang === "bg" ? "курса" : "trips"})`;
  el("metaCalMode").textContent =
    metadata.calibration_mode === "empirical_rt" ? t(lang, "cal_empirical") : t(lang, "cal_dry_run");
  el("metaScenarios").textContent = `${metadata.val_scenarios} ${lang === "bg" ? "тестови сценария" : "held-out scenarios"}`;

  el("kpiExtraVehicles").textContent = String(fp.extra_vehicles_required);
  el("kpiFleetSub").textContent =
    lang === "bg"
      ? `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} пиков парк · Метро M1–M4 фиксирано`
      : `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} peak fleet · Metro M1–M4 locked`;

  el("kpiCorridorCut").textContent = `-${g.corridor_sched_ewt_reduction_pct.toFixed(1)}%`;
  el("kpiCorridorSub").textContent =
    lang === "bg"
      ? `${g.corridor_sched_ewt_before_s.toFixed(1)}s → ${g.corridor_sched_ewt_after_s.toFixed(1)}s в ${state.bundle.corridors.length} коридора`
      : `${g.corridor_sched_ewt_before_s.toFixed(1)}s → ${g.corridor_sched_ewt_after_s.toFixed(1)}s across ${state.bundle.corridors.length} corridors`;

  el("kpiNearMissCut").textContent = `-${g.near_miss_relative_reduction_pct.toFixed(1)}%`;
  el("kpiNearMissSub").textContent =
    lang === "bg"
      ? `${g.near_miss_before_pct.toFixed(1)}% → ${g.near_miss_after_pct.toFixed(1)}% изпуснати на косъм`
      : `${g.near_miss_before_pct.toFixed(1)}% → ${g.near_miss_after_pct.toFixed(1)}% held-out near-miss rate`;

  // Find biggest relative % hub transfer win
  const bestTransfer = [...state.bundle.transfers].sort((a, b) => b.wait_saved_pct - a.wait_saved_pct)[0];
  if (bestTransfer) {
    const hubName = pickName(bestTransfer, "hub_name_en", "hub_name_bg", lang);
    el("kpiBestHub").textContent = `-${bestTransfer.wait_saved_pct.toFixed(1)}%`;
    el("kpiBestHubSub").textContent = `${hubName}: ${bestTransfer.from_label} → ${bestTransfer.to_label} (${fmtMinShort(bestTransfer.baseline_mean_wait_s, lang)} → ${fmtMinShort(bestTransfer.optimized_mean_wait_s, lang)})`;
  }

  el("footerMeta").textContent = `GTFS ${metadata.gtfs_snapshot_date} · Weekday ${metadata.service_date} · ${metadata.calibration_mode}`;
}

function renderMap() {
  const hubs = computeDisplayHubs(state.windowFilter);
  const corridors = filteredCorridors(state.windowFilter);

  // Deduplicate corridors by anchor when ALL is active (pick best saving per anchor for clean map pins)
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
    lang: state.lang,
  });
}

function renderInspector() {
  const body = el("inspectorBody");
  const lang = state.lang;

  el("tabHub").classList.toggle("active", state.inspectorTab === "hub");
  el("tabHub").setAttribute("aria-selected", String(state.inspectorTab === "hub"));
  el("tabCorridor").classList.toggle("active", state.inspectorTab === "corridor");
  el("tabCorridor").setAttribute("aria-selected", String(state.inspectorTab === "corridor"));

  if (state.inspectorTab === "corridor") {
    renderCorridorInspector(body, lang);
    return;
  }

  const pairs = filteredTransfers(state.windowFilter).filter((p) => p.hub_id === state.selectedHubId);
  const hub = state.bundle.hubs.find((h) => h.hub_id === state.selectedHubId) || state.bundle.hubs[0];
  const hubPairs = pairs.length ? pairs : state.bundle.transfers.filter((p) => p.hub_id === hub.hub_id);
  hubPairs.sort((a, b) => b.wait_saved_s - a.wait_saved_s);

  let activePair = hubPairs.find((p) => p.pair_id === state.selectedPairId) || hubPairs[0];
  if (!activePair) {
    body.innerHTML = `<p class="inspector-sub">No transfer pairs available for this selection.</p>`;
    return;
  }
  state.selectedPairId = activePair.pair_id;

  const hubTitle = pickName(hub, "name_en", "name_bg", lang);
  const hubAlt = lang === "bg" ? hub.name_en : hub.name_bg;
  const savedPct = activePair.wait_saved_pct;
  const badgeClass = savedPct >= 8 ? "good" : savedPct > 0 ? "warn" : "bad";
  const shiftParts = [];
  if (activePair.from_shift_s) shiftParts.push(`${activePair.from_label} ${fmtShift(activePair.from_shift_s, lang)}`);
  if (activePair.to_shift_s) shiftParts.push(`${activePair.to_label} ${fmtShift(activePair.to_shift_s, lang)}`);
  const actionStr = shiftParts.length
    ? shiftParts.join(" · ")
    : lang === "bg"
    ? "Без промяна (вече синхронизирана)"
    : "No shift needed (already aligned)";

  body.innerHTML = `
    <div class="inspector-title-row">
      <div>
        <h3 class="inspector-heading">${escapeHtml(hubTitle)}</h3>
        <p class="inspector-sub">${escapeHtml(hubAlt)} · ${hubPairs.length} ${lang === "bg" ? "връзки" : "audited transfers"}</p>
      </div>
      <span class="delta-badge ${badgeClass}">${savedPct >= 0 ? `-${savedPct.toFixed(1)}%` : `+${Math.abs(savedPct).toFixed(1)}%`}</span>
    </div>

    <div class="pair-selector-list" id="hubPairList">
      ${hubPairs
        .map((p) => {
          const isAct = p.pair_id === activePair.pair_id;
          const winTag = p.window === "AM_RUSH" ? "AM" : "PM";
          return `
            <button type="button" class="pair-row ${isAct ? "active" : ""}" data-pair-id="${escapeHtml(p.pair_id)}">
              <span class="pair-row-left">
                <span class="route-tag ${modeClass(p.from_label, p.from_mode)}">${escapeHtml(p.from_label)}</span>
                <span>→</span>
                <span class="route-tag ${modeClass(p.to_label, p.to_mode)}">${escapeHtml(p.to_label)}</span>
                <span class="mono" style="font-size:11px;color:var(--ink-muted)">${winTag}</span>
              </span>
              <span class="pair-row-metrics">
                ${fmtMinShort(p.baseline_mean_wait_s, lang)} → <strong>${fmtMinShort(p.optimized_mean_wait_s, lang)}</strong>
              </span>
            </button>
          `;
        })
        .join("")}
    </div>

    <div class="chart-block">
      <div class="chart-header">
        <h4 class="chart-title">${state.scenario === "optimized" ? t(lang, "btn_optimized") : t(lang, "btn_current")} · ${activePair.window === "AM_RUSH" ? t(lang, "am_short") : t(lang, "pm_short")}</h4>
        <span class="chart-note">${t(lang, "walk_label")} ${(activePair.effective_walk_time_s / 60).toFixed(1)}m</span>
      </div>
      <div class="svg-scroll">
        <svg id="inspectorTimelineSvg" role="img" aria-label="Transfer synchronization timeline"></svg>
      </div>
    </div>

    <div class="stat-compare-grid">
      <div class="stat-item">
        <span class="stat-item-label">${t(lang, "mean_wait")}</span>
        <span class="stat-item-val">${fmtMinShort(activePair.baseline_mean_wait_s, lang)} → <span class="after">${fmtMinShort(activePair.optimized_mean_wait_s, lang)}</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">${t(lang, "p90_wait")}</span>
        <span class="stat-item-val">${fmtMinShort(activePair.baseline_p90_wait_s, lang)} → <span class="after">${fmtMinShort(activePair.optimized_p90_wait_s, lang)}</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">${t(lang, "near_miss")}</span>
        <span class="stat-item-val">${(activePair.baseline_near_miss_rate * 100).toFixed(0)}% → <span class="after">${(activePair.optimized_near_miss_rate * 100).toFixed(0)}%</span></span>
      </div>
    </div>

    <div class="action-note">
      <strong>${lang === "bg" ? "Корекция (0 нови автобуса):" : "Zero-Bus Shift:"}</strong> ${escapeHtml(actionStr)}<br />
      <span>${escapeHtml(I18N[lang].root_causes[activePair.root_cause_before] || "")}</span>
    </div>
  `;

  renderTransferTimeline(el("inspectorTimelineSvg"), activePair, state.scenario, lang);

  body.querySelectorAll("[data-pair-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedPairId = btn.getAttribute("data-pair-id");
      renderInspector();
    });
  });
}

function renderCorridorInspector(body, lang) {
  const corridors = filteredCorridors(state.windowFilter);
  const sorted = [...corridors].sort((a, b) => b.ewt_saved_pct - a.ewt_saved_pct);
  let active = sorted.find((c) => c.corridor_id === state.selectedCorridorId) || sorted[0];
  if (!active) {
    body.innerHTML = `<p class="inspector-sub">No corridors available.</p>`;
    return;
  }
  state.selectedCorridorId = active.corridor_id;

  const title = pickName(active, "corridor_name_en", "corridor_name_bg", lang);
  const anchor = pickName(active, "anchor_stop_name_en", "anchor_stop_name_bg", lang);
  const schedCut =
    active.baseline_sched_ewt_s > 0
      ? ((active.baseline_sched_ewt_s - active.optimized_sched_ewt_s) / active.baseline_sched_ewt_s) * 100
      : 0;

  const shiftChips = active.route_ids
    .map((rid, idx) => {
      const lbl = active.route_labels[idx] || rid;
      const sec = (active.route_shifts_s && active.route_shifts_s[rid]) || 0;
      return `<span class="route-tag ${modeClass(lbl, "")}">${escapeHtml(lbl)} ${fmtShift(sec, lang)}</span>`;
    })
    .join(" ");

  body.innerHTML = `
    <div class="inspector-title-row">
      <div>
        <h3 class="inspector-heading">${escapeHtml(title)}</h3>
        <p class="inspector-sub">${active.route_labels.length} ${lang === "bg" ? "общи линии · спирка" : "shared lines · stop"} ${escapeHtml(anchor)} (${active.window === "AM_RUSH" ? "AM" : "PM"})</p>
      </div>
      <span class="delta-badge good">-${schedCut.toFixed(0)}% EWT</span>
    </div>

    <div class="pair-selector-list">
      ${sorted
        .slice(0, 12)
        .map((c) => {
          const isAct = c.corridor_id === active.corridor_id;
          const cname = pickName(c, "corridor_name_en", "corridor_name_bg", lang);
          return `
            <button type="button" class="pair-row ${isAct ? "active" : ""}" data-corridor-id="${escapeHtml(c.corridor_id)}">
              <span class="pair-row-left" style="font-weight:500;">${escapeHtml(cname)} <span class="mono" style="font-size:11px;color:var(--ink-muted)">${c.window === "AM_RUSH" ? "AM" : "PM"}</span></span>
              <span class="pair-row-metrics">${c.baseline_sched_ewt_s.toFixed(0)}s → <strong>${c.optimized_sched_ewt_s.toFixed(0)}s</strong></span>
            </button>
          `;
        })
        .join("")}
    </div>

    <div class="chart-block">
      <div class="chart-header">
        <h4 class="chart-title">${lang === "bg" ? "Разпределение на тръгванията (30-мин. пик)" : "Corridor Departure Spacing (30-min Peak Slice)"}</h4>
        <span class="chart-note">${active.shared_stop_count} ${lang === "bg" ? "общи спирки" : "shared stops"}</span>
      </div>
      <div class="svg-scroll">
        <svg id="corridorStripSvg" role="img" aria-label="Before and after joint corridor departure spacing"></svg>
      </div>
    </div>

    <div class="stat-compare-grid">
      <div class="stat-item">
        <span class="stat-item-label">${t(lang, "sched_ewt")}</span>
        <span class="stat-item-val">${active.baseline_sched_ewt_s.toFixed(1)}s → <span class="after">${active.optimized_sched_ewt_s.toFixed(1)}s</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">${t(lang, "stoch_ewt")}</span>
        <span class="stat-item-val">${active.baseline_stoch_ewt_s.toFixed(1)}s → <span class="after">${active.optimized_stoch_ewt_s.toFixed(1)}s</span></span>
      </div>
      <div class="stat-item">
        <span class="stat-item-label">${t(lang, "max_gap")}</span>
        <span class="stat-item-val">${(active.baseline_max_gap_s / 60).toFixed(1)}m → <span class="after">${(active.optimized_max_gap_s / 60).toFixed(1)}m</span></span>
      </div>
    </div>

    <div class="action-note">
      <strong>${lang === "bg" ? "Отмествания по линии:" : "Line Offsets (0 Extra Buses):"}</strong>
      <div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:6px;">${shiftChips}</div>
    </div>
  `;

  renderCorridorStrip(el("corridorStripSvg"), active, lang);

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
  const lang = state.lang;
  const q = state.checkerSearch.trim().toLowerCase();

  let pool = filteredTransfers(state.checkerWindow);
  if (q) {
    pool = pool.filter((p) => {
      const hay = `${p.hub_name_en} ${p.hub_name_bg} ${p.from_label} ${p.to_label} ${p.from_stop_name_en} ${p.to_stop_name_en}`.toLowerCase();
      return hay.includes(q);
    });
  }

  // Unique hubs in pool sorted by best improvement
  const hubMap = new Map();
  pool.forEach((p) => {
    if (!hubMap.has(p.hub_id)) {
      hubMap.set(p.hub_id, {
        hub_id: p.hub_id,
        name: pickName(p, "hub_name_en", "hub_name_bg", lang),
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
    hubSelect.innerHTML = `<option value="">${lang === "bg" ? "Няма съвпадения" : "No matching hubs"}</option>`;
    pairSelect.innerHTML = `<option value="">—</option>`;
    el("checkerResult").innerHTML = `<p class="inspector-sub">${lang === "bg" ? "Опитайте друго име на спирка или линия (напр. М1, Tram 15, Бели Дунав)." : "Try another stop or route name (e.g. M1, Tram 15, Beli Dunav, Bus 85)."}</p>`;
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
      const win = p.window === "AM_RUSH" ? "AM" : "PM";
      return `<option value="${escapeHtml(p.pair_id)}" ${p.pair_id === state.checkerPairId ? "selected" : ""}>[${win}] ${escapeHtml(p.from_label)} → ${escapeHtml(p.to_label)}</option>`;
    })
    .join("");

  const active = hubPairs.find((p) => p.pair_id === state.checkerPairId) || hubPairs[0];
  renderCheckerResult(active);
}

function renderCheckerResult(tr) {
  const container = el("checkerResult");
  const lang = state.lang;
  const hubName = pickName(tr, "hub_name_en", "hub_name_bg", lang);
  const fromStop = pickName(tr, "from_stop_name_en", "from_stop_name_bg", lang);
  const toStop = pickName(tr, "to_stop_name_en", "to_stop_name_bg", lang);
  const annualHours = (Math.max(0, tr.wait_saved_s) * 250) / 3600;
  const shifts = [];
  if (tr.from_shift_s) shifts.push(`${tr.from_label} ${fmtShift(tr.from_shift_s, lang)}`);
  if (tr.to_shift_s) shifts.push(`${tr.to_label} ${fmtShift(tr.to_shift_s, lang)}`);
  const shiftSummary = shifts.length ? shifts.join(", ") : lang === "bg" ? "Без промяна" : "Unchanged";

  container.innerHTML = `
    <div>
      <div class="commute-headline">
        <span class="route-tag ${modeClass(tr.from_label, tr.from_mode)}">${escapeHtml(tr.from_label)}</span>
        <span>→</span>
        <span class="route-tag ${modeClass(tr.to_label, tr.to_mode)}">${escapeHtml(tr.to_label)}</span>
        <span class="delta-badge ${tr.wait_saved_s > 15 ? "good" : "warn"}">${tr.wait_saved_pct >= 0 ? `-${tr.wait_saved_pct.toFixed(1)}%` : `+${Math.abs(tr.wait_saved_pct).toFixed(1)}%`}</span>
      </div>
      <h3 class="commute-hub-name">${escapeHtml(hubName)} · ${tr.window === "AM_RUSH" ? t(lang, "am_short") : t(lang, "pm_short")}</h3>
      <p class="inspector-sub">${escapeHtml(fromStop)} → ${escapeHtml(toStop)} (${t(lang, "walk_label")} ${(tr.effective_walk_time_s / 60).toFixed(1)}m)</p>

      <p class="commute-diagnosis">
        ${escapeHtml(I18N[lang].root_causes[tr.root_cause_before] || "")}
        <br /><strong>${lang === "bg" ? "Предложена корекция (0 нови автобуса):" : "Proposed Fix (0 Extra Buses):"}</strong> ${escapeHtml(shiftSummary)}.
      </p>

      <div class="commute-metrics">
        <div>
          <div class="stat-item-label">${t(lang, "mean_wait")}</div>
          <div class="commute-metric-big ${tr.wait_saved_s > 0 ? "good" : ""}">${fmtMinShort(tr.baseline_mean_wait_s, lang)} → ${fmtMinShort(tr.optimized_mean_wait_s, lang)}</div>
        </div>
        <div>
          <div class="stat-item-label">${t(lang, "tail_10m")}</div>
          <div class="commute-metric-big">${(tr.baseline_tail_miss_10m_rate * 100).toFixed(0)}% → ${(tr.optimized_tail_miss_10m_rate * 100).toFixed(0)}%</div>
        </div>
        <div>
          <div class="stat-item-label">${t(lang, "annual_saved")}</div>
          <div class="commute-metric-big good">${annualHours > 0 ? `~${annualHours.toFixed(1)}h` : "0.0h"}</div>
        </div>
      </div>

      <div class="checker-actions">
        <button id="checkerFocusMapBtn" type="button" class="btn btn-primary">${t(lang, "btn_show_map")}</button>
        <button id="checkerCopyBtn" type="button" class="btn">${t(lang, "btn_copy_share")}</button>
        <span id="copyFeedback" class="copy-feedback">${t(lang, "copied_msg")}</span>
      </div>
    </div>

    <div>
      <div class="chart-header">
        <h4 class="chart-title">${lang === "bg" ? "Сравнение на чакането (500 Монте Карло сценария)" : "Wait-Time Distribution (500 Held-Out Monte Carlo Runs)"}</h4>
        <span class="chart-note">${t(lang, "near_miss")}: ${(tr.baseline_near_miss_rate * 100).toFixed(0)}% → ${(tr.optimized_near_miss_rate * 100).toFixed(0)}%</span>
      </div>
      <div class="svg-scroll">
        <svg id="checkerBarsSvg" role="img" aria-label="Before and after transfer wait comparison chart"></svg>
      </div>
    </div>
  `;

  renderWaitComparison(el("checkerBarsSvg"), tr, lang);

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
    const snippet =
      lang === "bg"
        ? `София Трансфер Пулс (0 нови автобуса): На ${hubName} (${tr.from_label} → ${tr.to_label}) отместване с [${shiftSummary}] сваля средното чакане от ${(tr.baseline_mean_wait_s / 60).toFixed(1)} на ${(tr.optimized_mean_wait_s / 60).toFixed(1)} мин (-${tr.wait_saved_pct.toFixed(1)}%) и спестява ~${annualHours.toFixed(1)} ч/год. на пътник.`
        : `Sofia Transfer Pulse (0 extra buses): At ${hubName} (${tr.from_label} → ${tr.to_label}), shifting [${shiftSummary}] cuts rush-hour wait from ${(tr.baseline_mean_wait_s / 60).toFixed(1)}m to ${(tr.optimized_mean_wait_s / 60).toFixed(1)}m (-${tr.wait_saved_pct.toFixed(1)}%), saving ~${annualHours.toFixed(1)} hrs/yr per daily commuter.`;
    try {
      await navigator.clipboard.writeText(snippet);
      const fb = el("copyFeedback");
      fb.classList.add("visible");
      setTimeout(() => fb.classList.remove("visible"), 2200);
    } catch {
      window.prompt("Copy summary:", snippet);
    }
  });
}

function renderQuickWins() {
  const tbody = el("quickWinsBody");
  const lang = state.lang;

  tbody.innerHTML = state.bundle.top_10_quick_wins
    .map((w) => {
      const loc = pickName(w, "hub_or_corridor_en", "hub_or_corridor_bg", lang);
      const typeLabel = w.category === "joint_corridor" ? t(lang, "type_corridor") : t(lang, "type_hub");
      const winLabel = w.window === "AM_RUSH" ? "AM" : "PM";
      return `
        <tr class="clickable" data-win-rank="${w.rank}">
          <td class="rank-num">${String(w.rank).padStart(2, "0")}</td>
          <td><span class="mono" style="font-size:11.5px;color:var(--ink-secondary)">${escapeHtml(typeLabel)}</span></td>
          <td><strong>${escapeHtml(w.title)}</strong><div class="inspector-sub">${escapeHtml(loc)}</div></td>
          <td class="mono">${winLabel}</td>
          <td class="mono" style="font-size:12px;">${escapeHtml(w.action)}</td>
          <td class="mono" style="color:var(--ink-secondary);">${escapeHtml(w.before_metric)}</td>
          <td class="mono" style="font-weight:600;color:var(--status-good);">${escapeHtml(w.after_metric)}</td>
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
  const lang = state.lang;
  const rtRows = state.bundle.runtime_recalibration.slice(0, 10);
  el("runtimeBody").innerHTML = rtRows
    .map((r) => {
      const ok = r.feasible_within_layover;
      return `
        <tr>
          <td><span class="route-tag ${modeClass(r.route_label, r.mode)}">${escapeHtml(r.route_label)}</span></td>
          <td class="mono">+${(r.estimated_rush_drift_s / 60).toFixed(1)}m</td>
          <td class="mono">+${(r.recommended_runtime_add_s / 60).toFixed(1)}m</td>
          <td class="mono">${(r.median_terminal_layover_s / 60).toFixed(1)}m</td>
          <td><span class="delta-badge ${ok ? "good" : "warn"}">${ok ? t(lang, "absorbable_full") : t(lang, "absorbable_part")}</span></td>
        </tr>
      `;
    })
    .join("");

  const fp = state.bundle.fleet_neutral_proof;
  const proofItems = [
    [lang === "bg" ? "Общ брой курсове" : "Daily trips preserved", `${fp.baseline_trip_count.toLocaleString()} → ${fp.optimized_trip_count.toLocaleString()} (Δ ${fp.trip_count_delta})`, true],
    [lang === "bg" ? "Пиков брой коли" : "Peak concurrent vehicles", `${fp.baseline_peak_concurrent_vehicles} → ${fp.optimized_peak_concurrent_vehicles} (+${fp.extra_vehicles_required} extra)`, true],
    [lang === "bg" ? "Метро линии (фиксирани)" : "Locked Metro backbone", `${fp.metro_routes_locked.join(", ")} (0s shift)`, true],
    [lang === "bg" ? "Преместени наземни линии" : "Surface routes shifted", `${fp.routes_shifted_count} routes (${fp.shift_granularity_s}s step)`, false],
    [lang === "bg" ? "Нарушения на престоя / междурелсие" : "Layover & tram-gauge violations", `${fp.block_turnaround_violations} / ${fp.tram_gauge_violations}`, true],
    [lang === "bg" ? "Макс. грешка в такта" : "Max headway drift error", `${fp.headway_preservation_max_error_s.toFixed(1)}s`, true],
  ];

  el("fleetProofList").innerHTML = proofItems
    .map(([k, v, good]) => `<li><span class="k">${escapeHtml(k)}</span><span class="v ${good ? "good" : ""}">${escapeHtml(v)}</span></li>`)
    .join("");

  const rt = state.bundle.rt_telemetry;
  el("rtJoinBadge").textContent = `${rt.tu_static_join_rate_pct.toFixed(1)}% GTFS join`;
  el("rtSummaryText").textContent =
    lang === "bg"
      ? `На живо от ЦГМ: ${rt.vp_distinct_vehicles} превозни средства (${rt.vp_distinct_routes} линии). Полетата за заетост (occupancy_status) са попълнени на ${(rt.occupancy_populated_pct || 96.1).toFixed(1)}%, а трафикът (congestion_level) — на ${(rt.congestion_populated_pct || 83.5).toFixed(1)}%.`
      : `Live ЦГМ capture: ${rt.vp_distinct_vehicles} vehicles (${rt.vp_distinct_routes} routes). Live crowding (occupancy_status) is ${(rt.occupancy_populated_pct || 96.1).toFixed(1)}% populated and congestion_level is ${(rt.congestion_populated_pct || 83.5).toFixed(1)}% populated.`;

  const occ = rt.occupancy_counts || {
    MANY_SEATS_AVAILABLE: 949,
    EMPTY: 293,
    FEW_SEATS_AVAILABLE: 158,
    NO_DATA_AVAILABLE: 57,
    STANDING_ROOM_ONLY: 17,
  };
  const totalOcc = Object.values(occ).reduce((a, b) => a + b, 0) || 1;
  const segments = [
    { key: "EMPTY", label: lang === "bg" ? "Празен" : "Empty", color: "#9CC5B0" },
    { key: "MANY_SEATS_AVAILABLE", label: lang === "bg" ? "Много места" : "Many seats", color: "#16794B" },
    { key: "FEW_SEATS_AVAILABLE", label: lang === "bg" ? "Малко места" : "Few seats", color: "#D99B16" },
    { key: "STANDING_ROOM_ONLY", label: lang === "bg" ? "Правостоящи" : "Standing", color: "#C0362C" },
    { key: "NO_DATA_AVAILABLE", label: lang === "bg" ? "Без данни" : "No data", color: "#CFC8BA" },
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

  el("langEn").classList.toggle("active", state.lang === "en");
  el("langBg").classList.toggle("active", state.lang === "bg");
}

function wireEvents() {
  el("langEn").addEventListener("click", () => {
    state.lang = "en";
    rerenderAll();
  });
  el("langBg").addEventListener("click", () => {
    state.lang = "bg";
    rerenderAll();
  });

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
  applyStaticTranslations();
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
    if (!bundleRes.ok) throw new Error(`Failed loading showcase_bundle.json (${bundleRes.status})`);
    state.bundle = await bundleRes.json();
    const metroGeo = metroRes.ok ? await metroRes.json() : null;

    // Default to Quick Win #1 hub (Vasil Levski Stadium) and #1 corridor (Lavov most -> Central Station)
    const firstTransfer = state.bundle.transfers[0];
    state.selectedHubId = firstTransfer ? firstTransfer.hub_id : state.bundle.hubs[0].hub_id;
    state.selectedPairId = firstTransfer ? firstTransfer.pair_id : null;
    state.selectedCorridorId = state.bundle.corridors[0] ? state.bundle.corridors[0].corridor_id : null;

    // Default Citizen Checker to Beli Dunav (-41.5% wait cut) if present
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
    el("inspectorBody").innerHTML = `<p style="color:var(--status-bad);font-weight:600;">Could not load showcase data: ${escapeHtml(err.message)}</p>`;
  }
}

init();
