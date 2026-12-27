/**
 * Native Bulgarian localization, smart Sofia place-name title-casing,
 * and transit label formatting helpers for Sofia Transfer Pulse.
 */

export const ROOT_CAUSES_BG = {
  schedule_misalignment:
    "Разминаване в разписанието: следващото превозно средство тръгва точно преди или твърде скоро след пристигането и ходенето пеша.",
  incoming_delay_drift:
    "Пиково закъснение на входящата линия: на хартия връзката изглежда добре, но реалният трафик кара пътниците да я изпускат на косъм.",
  headway_beat:
    "Различни интервали: разминаващите се тактове между двете линии създават периодични дълги чакания, които фазовото подравняване смекчава.",
  well_aligned: "Вече добре синхронизирана връзка с минимално излишно чакане.",
};

const BG_ACRONYMS = new Set([
  "ИЕЦ", "СУ", "СК", "ЦСКА", "УАСГ", "НДК", "ЦГМ", "МЦ", "БАН", "БНТ",
  "БНР", "ВМА", "МВР", "МБАЛ", "СБАЛ", "УМБАЛ", "СО", "ОУ", "АЕЦ", "БДЖ", "ТЕЦ",
  "М1", "М2", "М3", "М4", "M1", "M2", "M3", "M4", "II", "III", "IV",
]);

const BG_LOWER_WORDS = new Set([
  "на", "за", "от", "до", "и", "в", "с", "по", "при", "под", "над", "към", "или",
]);

const BG_ABBREV_PREFIXES = new Set([
  "пл.", "ул.", "бул.", "ж.к.", "кв.", "к-с", "ген.", "проф.", "акад.", "д-р", "бл.", "в.з.", "м.", "с.", "гр.", "кв",
]);

/**
 * Formats ALL-CAPS Bulgarian GTFS stop/hub names into clean editorial Title Case
 * while preserving genuine acronyms (НДК, ИЕЦ, СУ, ЦСКА, УАСГ, УМБАЛ) and prefixes (пл., ул., ж.к.).
 */
export function formatBgPlace(raw) {
  if (!raw) return "";
  const str = String(raw).trim();
  const spaced = str
    .replace(/([А-Яа-я]{2,}\.)([А-Яа-я])/g, "$1 $2")
    .replace(/\s+-\s+/g, " – ");

  if (spaced.includes("→")) {
    return spaced
      .split("→")
      .map((part) => formatBgPlace(part))
      .join(" → ");
  }

  const letters = spaced.replace(/[^А-Яа-яA-Za-z]/g, "");
  const upperLetters = spaced.replace(/[^А-ЯA-Z]/g, "");
  if (letters.length > 0 && upperLetters.length / letters.length < 0.72) {
    return spaced;
  }

  const tokens = spaced.split(/\s+/);
  return tokens
    .map((token, idx) => {
      if (!token) return token;
      if (token === "–" || token === "-") return token;

      const cleanUpper = token.replace(/^[("']+|[)"',;:]+$/g, "").toUpperCase();
      if (BG_ACRONYMS.has(cleanUpper)) {
        return token.toUpperCase();
      }

      const lower = token.toLowerCase();

      // Single-letter person initials like "Г. М. Димитров" (keep uppercase when followed by another initial or capitalized name, except "с." / "м." at start)
      if (/^[а-я]\.$/.test(lower) && (idx > 0 || (tokens[idx + 1] && /^[а-яА-Я]\.$/.test(tokens[idx + 1])))) {
        return lower.toUpperCase();
      }

      if (BG_ABBREV_PREFIXES.has(lower)) {
        if (idx === 0) {
          return lower.charAt(0).toUpperCase() + lower.slice(1);
        }
        return lower;
      }

      if (idx > 0 && BG_LOWER_WORDS.has(lower)) {
        return lower;
      }

      if (lower.includes("-")) {
        return lower
          .split("-")
          .map((p, pi) => {
            if (/^\d+$/.test(p) || (pi > 0 && p.length <= 2)) return p;
            return p ? p.charAt(0).toUpperCase() + p.slice(1) : p;
          })
          .join("-");
      }

      if (/^[а-я]\.[а-я]\.?$/.test(lower)) {
        return lower.toUpperCase();
      }

      return lower.charAt(0).toUpperCase() + lower.slice(1);
    })
    .join(" ");
}

/**
 * Localizes English GTFS route labels into native Bulgarian:
 * "Metro M1" -> "Метро М1", "Tram 15" -> "Трамвай 15",
 * "Trolley E186" -> "Тролей E186", "Bus 404" -> "Автобус 404".
 */
export function bgRouteLabel(label) {
  if (!label) return "";
  return String(label)
    .replace(/\bMetro\s+M(\d+)/gi, "Метро М$1")
    .replace(/\bMetro\b/gi, "Метро")
    .replace(/\bTram\b/gi, "Трамвай")
    .replace(/\bTrolley\b/gi, "Тролей")
    .replace(/\bBus\b/gi, "Автобус");
}

/**
 * Localizes quick-win action & metric text strings coming from showcase_bundle.json.
 */
export function localizeActionBg(action) {
  if (!action) return "";
  return bgRouteLabel(action)
    .replace(/\(AM\)/g, "(сутрин)")
    .replace(/\(PM\)/g, "(вечер)")
    .replace(/\bmin\b/g, "мин")
    .replace(/(\d)m\b/g, "$1 мин");
}

export function localizeMetricBg(metric) {
  if (!metric) return "";
  const s = String(metric);
  // Corridor format: "EWT 50s (sched 54s, clump 37%)" -> "50 сек излишно чакане · 37% струпване"
  const corrMatch = s.match(/EWT\s+(\d+(?:\.\d+)?)s\s*\(sched\s+(\d+(?:\.\d+)?)s,\s*clump\s+(\d+(?:\.\d+)?)%\)/i);
  if (corrMatch) {
    return `${corrMatch[2]} сек пауза · ${corrMatch[3]}% струпване`;
  }
  // Hub format: "10.6 min wait (P90 22.0 min)" -> "10.6 мин (най-лошо 22.0 мин)"
  const waitMatch = s.match(/(\d+(?:\.\d+)?)\s*min\s+wait\s*\(P90\s+(\d+(?:\.\d+)?)\s*min\)/i);
  if (waitMatch) {
    return `${waitMatch[1]} мин чакане`;
  }
  return s
    .replace(/\bmin wait\b/gi, "мин чакане")
    .replace(/\bmin\b/gi, "мин")
    .replace(/\bsched\b/gi, "план")
    .replace(/\bclump\b/gi, "струпване")
    .replace(/(\d+(?:\.\d+)?)s\b/g, "$1 сек");
}

export function localizeQuickWinTitleBg(win) {
  const place = formatBgPlace(win.hub_or_corridor_bg || win.hub_or_corridor_en);
  if (win.category === "joint_corridor") {
    const match = String(win.title || "").match(/\((\d+)\s+lines?\)/i);
    const countPart = match ? ` (${match[1]} линии)` : "";
    return `Коридор: ${place}${countPart}`;
  }
  const colonIdx = String(win.title || "").indexOf(":");
  const routesPart = colonIdx >= 0 ? bgRouteLabel(win.title.slice(colonIdx + 1).trim()) : "";
  return routesPart ? `${place}: ${routesPart}` : place;
}

export function fmtMinBg(seconds) {
  return `${(seconds / 60).toFixed(1)} мин`;
}

export function fmtShiftBg(seconds) {
  if (!seconds) return "0 мин";
  const sign = seconds > 0 ? "+" : "";
  const mins = (seconds / 60).toFixed(1).replace(/\.0$/, "");
  return `${sign}${mins} мин`;
}

export function fmtWindowBg(win, short = false) {
  if (win === "AM_RUSH") return short ? "Сутрин" : "Сутрешен пик (07:30–09:30)";
  if (win === "PM_RUSH") return short ? "Вечер" : "Вечерен пик (17:00–19:30)";
  return "Сутрин + Вечер";
}

export function fmtSecToHHMM(sec) {
  const total = Math.max(0, Math.round(sec));
  const hh = Math.floor(total / 3600) % 24;
  const mm = Math.floor((total % 3600) / 60);
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
}

export function fmtIntBg(n) {
  return Math.round(Number(n) || 0)
    .toString()
    .replace(/\B(?=(\d{3})+(?!\d))/g, " ");
}

export function modeClass(label, mode) {
  const upper = String(label || "").toUpperCase();
  if (upper.includes("M1") || upper.includes("М1")) return "metro-m1";
  if (upper.includes("M2") || upper.includes("М2")) return "metro-m2";
  if (upper.includes("M3") || upper.includes("М3")) return "metro-m3";
  if (upper.includes("M4") || upper.includes("М4")) return "metro-m4";
  const m = String(mode || "").toLowerCase();
  if (m.includes("tram") || upper.includes("TRAM") || upper.includes("ТРАМВАЙ")) return "mode-tram";
  if (m.includes("trolley") || upper.includes("TROLLEY") || upper.includes("ТРОЛЕЙ")) return "mode-trolley";
  return "mode-bus";
}

export function waitStatusColor(waitSec) {
  if (waitSec < 300) return "#16794B";
  if (waitSec <= 540) return "#B97810";
  return "#C0362C";
}
