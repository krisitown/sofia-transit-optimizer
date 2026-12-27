/**
 * Bilingual EN / BG dictionary and formatting helpers for Sofia Transfer Pulse.
 */

export const I18N = {
  en: {
    brand: "Sofia Transfer Pulse",
    nav_map: "Pulse Map & Timeline",
    nav_checker: "Check Your Transfer",
    nav_wins: "Top 10 Quick Wins",
    nav_proof: "Fleet Proof & Data",
    kicker: "Open Data Civic Analysis · Sofia Urban Mobility (ЦГМ)",
    hero_title: "Better Rush-Hour Transfers in Sofia—Without Buying a Single New Bus",
    hero_lead:
      "A Monte Carlo & CP-SAT timetable study across 55 Sofia transit hubs and 36 shared corridors. By shifting surface departure offsets in 30-second steps around Sofia's Metro backbone, missed connections and boulevard clumping drop while keeping the fleet 100% unchanged.",
    meta_schedule: "Analyzed Timetable",
    meta_mode: "Calibration Mode",
    meta_validation: "Out-of-Sample Validation",
    kpi_fleet_label: "Extra Vehicles Required",
    kpi_corridor_label: "Corridor Clumping EWT Cut",
    kpi_nearmiss_label: "Near-Miss Transfers (<3m)",
    kpi_besthub_label: "Best Single Hub Gain",
    map_section_title: "Sofia Transfer Pulse Map & Synchronization Inspector",
    map_section_sub:
      "Click any hub or shared corridor on the map to inspect real timetable departures and toggle Current vs. Zero-Bus Optimized schedules.",
    btn_current: "Current ЦГМ",
    btn_optimized: "Optimized (0 Buses)",
    win_all: "AM + PM",
    win_am: "AM 07:30–09:30",
    win_pm: "PM 17:00–19:30",
    layer_both: "Hubs & Corridors",
    layer_hubs: "Hubs",
    layer_corridors: "Corridors",
    leg_good: "< 5m wait",
    leg_warn: "5–9m wait",
    leg_bad: "> 9m wait",
    leg_corridor: "Shared Corridor",
    tab_hub: "Hub Transfer Timeline",
    tab_corridor: "Corridor De-Clumping",
    checker_title: "Check Your Own Sofia Transfer",
    checker_sub:
      "Search any of the 260 audited rush-hour transfer connections to see real wait-time risk, root cause, and annual hours saved for a daily commuter.",
    lbl_window: "Rush Window",
    lbl_search: "Filter Hub or Line",
    lbl_hub: "Transfer Hub",
    lbl_pair: "Connection (From → To)",
    wins_title: "Top 10 Zero-Budget Quick Wins",
    wins_sub:
      "Click any row to focus the hub or shared corridor on the map and inspect the exact timetable shift.",
    btn_download_csv: "Download Route Shifts CSV (ЦГМ)",
    th_type: "Type",
    th_location: "Hub / Corridor",
    th_window: "Peak",
    th_action: "Zero-Bus Action",
    th_before: "Before",
    th_after: "After",
    th_gain: "Gain",
    proof_title: "Schedule Realism & Fleet-Neutral Engineering Proof",
    proof_sub:
      "How unrealistic running times can be absorbed inside existing terminal layovers—and programmatic verification that zero new vehicles are added.",
    th_route: "Route",
    th_drift: "Est. Rush Drift",
    th_add: "Recommended Add",
    th_layover: "Median Layover",
    th_feas: "0-Bus Feasibility",
    fleet_box_title: "Verified Zero-New-Bus Invariants",
    fleet_box_sub: "Checked programmatically across all daily trips after optimization.",
    rt_box_title: "Live ЦГМ Telemetry Signal Coverage",
    footer_left:
      "Open data source: Sofia Urban Mobility Centre (ЦГМ) GTFS & GTFS-RT (CC BY 4.0) · Basemap © OpenStreetMap contributors.",
    type_hub: "Hub Transfer",
    type_corridor: "Joint Corridor",
    am_short: "AM Rush",
    pm_short: "PM Rush",
    walk_label: "Walk",
    mean_wait: "Mean Wait",
    p90_wait: "P90 Worst-Case",
    near_miss: "Near-Miss (<3m)",
    tail_10m: "10+ Min Wait Risk",
    sched_ewt: "Scheduled EWT",
    stoch_ewt: "Stochastic EWT",
    max_gap: "Max Corridor Gap",
    annual_saved: "Commuter Time Saved / Yr",
    btn_show_map: "Focus on Map",
    btn_copy_share: "Copy Shareable Summary",
    copied_msg: "Copied to clipboard",
    absorbable_full: "100% absorbable (0 buses)",
    absorbable_part: "Tight layover (partial)",
    root_causes: {
      schedule_misalignment:
        "Schedule misalignment: the outgoing vehicle departs just before or too soon after riders walk over from the incoming line.",
      incoming_delay_drift:
        "Incoming rush-hour drift: looks acceptable on paper, but real-world surface delays push riders just behind the connecting departure.",
      headway_beat:
        "Headway beat cycle: differing intervals between incoming and outgoing lines create periodic long waits that phase alignment softens.",
      well_aligned:
        "Already well aligned with minimal excess waiting time.",
    },
    cal_dry_run: "Phase 1 Dry-Run (Jan 4 schedule + live RT signals)",
    cal_empirical: "Empirical Multi-Day Rush-Hour GPS Telemetry",
  },
  bg: {
    brand: "София Трансфер Пулс",
    nav_map: "Карта и синхронизация",
    nav_checker: "Провери своето прекачване",
    nav_wins: "Топ 10 бързи победи",
    nav_proof: "Доказателство: 0 нови автобуса",
    kicker: "Отворен граждански анализ · Център за градска мобилност (ЦГМ)",
    hero_title: "По-бързи прекачвания в София в час пик — без нито един нов автобус",
    hero_lead:
      "Монте Карло и CP-SAT оптимизация на разписанията в 55 възела и 36 общи коридора в София. Чрез прецизно отместване на тръгванията (стъпка 30 сек.) около метрото намаляваме изпуснатите връзки и струпването на автобуси при 100% непроменен брой превозни средства.",
    meta_schedule: "Анализирано разписание",
    meta_mode: "Режим на калибрация",
    meta_validation: "Извън-извадкова валидация",
    kpi_fleet_label: "Нужни нови превозни средства",
    kpi_corridor_label: "Спад на струпването (EWT)",
    kpi_nearmiss_label: "Изпуснати „на косъм“ (<3 мин)",
    kpi_besthub_label: "Най-голям ефект на възел",
    map_section_title: "Карта на прекачванията и интерактивна времева линия",
    map_section_sub:
      "Кликнете върху възел или общ коридор, за да разгледате реалните часове на тръгване и да сравните Текущо vs. Оптимизирано разписание (0 нови автобуса).",
    btn_current: "Текущо ЦГМ",
    btn_optimized: "Оптимизирано (0 нови)",
    win_all: "Сутрин + Вечер",
    win_am: "Сутрин 07:30–09:30",
    win_pm: "Вечер 17:00–19:30",
    layer_both: "Възли и коридори",
    layer_hubs: "Възли",
    layer_corridors: "Коридори",
    leg_good: "< 5 мин чакане",
    leg_warn: "5–9 мин чакане",
    leg_bad: "> 9 мин чакане",
    leg_corridor: "Общ коридор",
    tab_hub: "Синхронизация на възел",
    tab_corridor: "Разреждане на коридор",
    checker_title: "Провери своето прекачване в София",
    checker_sub:
      "Потърсете всяка от 260-те анализирани връзки в час пик, за да видите реалния риск от дълго чакане, причината и спестените часове годишно.",
    lbl_window: "Час пик",
    lbl_search: "Търси спирка или линия",
    lbl_hub: "Транспортен възел",
    lbl_pair: "Връзка (От → Към)",
    wins_title: "Топ 10 подобрения с бюджет 0 лв.",
    wins_sub:
      "Кликнете върху ред, за да приближите възела или коридора на картата и да видите точното отместване в минути.",
    btn_download_csv: "Свали CSV с отместванията (ЦГМ)",
    th_type: "Тип",
    th_location: "Възел / Коридор",
    th_window: "Пик",
    th_action: "Корекция (0 нови)",
    th_before: "Преди",
    th_after: "След",
    th_gain: "Полза",
    proof_title: "Реалистично времепътуване и доказателство за 0 нови автобуса",
    proof_sub:
      "Къде закъсненията могат да се поемат в наличния престой на крайните спирки — и автоматична проверка, че броят коли не се увеличава.",
    th_route: "Линия",
    th_drift: "Пиково закъснение",
    th_add: "Препоръч. добавка",
    th_layover: "Медианен престой",
    th_feas: "Без нови коли",
    fleet_box_title: "Потвърдени ограничения (0 нови превозни средства)",
    fleet_box_sub: "Проверени автоматично върху всички курсове за деня след оптимизацията.",
    rt_box_title: "Покритие на живите данни от ЦГМ",
    footer_left:
      "Отворени данни: Център за градска мобилност (ЦГМ) GTFS & GTFS-RT (CC BY 4.0) · Карта © OpenStreetMap.",
    type_hub: "Прекачване",
    type_corridor: "Общ коридор",
    am_short: "Сутрешен пик",
    pm_short: "Вечерен пик",
    walk_label: "Пеша",
    mean_wait: "Средно чакане",
    p90_wait: "P90 най-лошо",
    near_miss: "Изпуснати (<3 мин)",
    tail_10m: "Риск >10 мин чакане",
    sched_ewt: "Планово EWT",
    stoch_ewt: "Стохастично EWT",
    max_gap: "Макс. интервал",
    annual_saved: "Спестено време / год.",
    btn_show_map: "Покажи на картата",
    btn_copy_share: "Копирай за LinkedIn",
    copied_msg: "Копирано!",
    absorbable_full: "100% поемаемо (0 нови)",
    absorbable_part: "Къс престой (частично)",
    root_causes: {
      schedule_misalignment:
        "Разминаване в разписанието: следващата линия тръгва точно преди или твърде рано след пристигането и ходенето пеша.",
      incoming_delay_drift:
        "Пиково закъснение на входящата линия: на хартия връзката изглежда добре, но реалният трафик кара пътниците да я изпускат на косъм.",
      headway_beat:
        "Различни интервали: разминаващите се тактове между линиите създават периодични дълги чакания, които фазовото подравняване смекчава.",
      well_aligned: "Вече добре синхронизирана връзка с минимално излишно чакане.",
    },
    cal_dry_run: "Фаза 1 тест (разписание 4 ян. + живи RT сигнали)",
    cal_empirical: "Емпирични многодневни GPS данни в час пик",
  },
};

export function t(lang, key) {
  return (I18N[lang] && I18N[lang][key]) || I18N.en[key] || key;
}

export function fmtMin(seconds) {
  return `${(seconds / 60).toFixed(1)} min`;
}

export function fmtMinShort(seconds, lang = "en") {
  const unit = lang === "bg" ? "мин" : "m";
  return `${(seconds / 60).toFixed(1)}${unit}`;
}

export function fmtShift(seconds, lang = "en") {
  if (!seconds) return lang === "bg" ? "0 мин" : "0m";
  const sign = seconds > 0 ? "+" : "";
  const mins = (seconds / 60).toFixed(1).replace(/\.0$/, "");
  return `${sign}${mins} ${lang === "bg" ? "мин" : "min"}`;
}

export function fmtSecToHHMM(sec) {
  const total = Math.max(0, Math.round(sec));
  const hh = Math.floor(total / 3600) % 24;
  const mm = Math.floor((total % 3600) / 60);
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
}

export function modeClass(label, mode) {
  const upper = String(label || "").toUpperCase();
  if (upper.includes("M1")) return "metro-m1";
  if (upper.includes("M2")) return "metro-m2";
  if (upper.includes("M3")) return "metro-m3";
  if (upper.includes("M4")) return "metro-m4";
  const m = String(mode || "").toLowerCase();
  if (m.includes("tram") || upper.startsWith("TRAM")) return "mode-tram";
  if (m.includes("trolley") || upper.startsWith("TROLLEY")) return "mode-trolley";
  return "mode-bus";
}

export function waitStatusColor(waitSec) {
  if (waitSec < 300) return "#16794B";
  if (waitSec <= 540) return "#B97810";
  return "#C0362C";
}

export function pickName(obj, enKey, bgKey, lang) {
  if (lang === "bg") return obj[bgKey] || obj[enKey] || "";
  return obj[enKey] || obj[bgKey] || "";
}
