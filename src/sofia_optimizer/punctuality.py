"""Module 5: 100% Empirical Sofia Public Transport Punctuality & Lateness Analyzer.

Aggregates real GTFS-RT stop-arrival delays (`hybrid_stop_arrivals`) and live
`rt_vehicle_positions` telemetry (speed, crowding, congestion) exclusively over
non-holiday weekdays (`is_normal_weekday`) unless explicitly requested otherwise.

NEVER fabricates dummy or synthetic statistics: when no sufficient empirical
weekday telemetry exists, returns `has_empirical_data=False` with empty lists.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import duckdb

from sofia_optimizer.etl import is_normal_weekday
from sofia_optimizer.gtfs_utils import format_iso_date, format_route_label, route_type_to_mode
from sofia_optimizer.models import (
    ETLResult,
    HourlyPunctualityPoint,
    ModePunctualitySummary,
    PunctualityDashboard,
    RoutePunctualityEntry,
    StopDelayPoint,
    WeekdayPunctualityPoint,
)

# Punctuality classification thresholds (seconds relative to official ЦГМ schedule)
EARLY_LT_SEC = -60.0          # > 1 min early (riders miss the vehicle)
ON_TIME_MAX_SEC = 180.0       # -1 min to +3 min = standard European on-time band
SLIGHTLY_LATE_MAX_SEC = 300.0 # +3 to +5 min
VERY_LATE_MAX_SEC = 600.0     # +5 to +10 min; > +10 min = severely late

WEEKDAY_NAMES: dict[int, tuple[str, str]] = {
    0: ("Monday", "Понеделник"),
    1: ("Tuesday", "Вторник"),
    2: ("Wednesday", "Сряда"),
    3: ("Thursday", "Четвъртък"),
    4: ("Friday", "Петък"),
}


def _pct(num: float, den: float) -> float:
    return round(100.0 * float(num) / max(float(den), 1.0), 1)


def _table_or_view_exists(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    row = con.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT table_name AS n FROM duckdb_tables() WHERE table_name = ?
            UNION ALL
            SELECT view_name AS n FROM duckdb_views() WHERE view_name = ?
        )
        """,
        [name, name],
    ).fetchone()
    return bool(row and row[0] > 0)


def build_punctuality_dashboard(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    include_holidays: bool = False,
    min_route_observations: int = 10,
) -> PunctualityDashboard:
    """Compute the 100% empirical Sofia Punctuality & Lateness Dashboard from DuckDB tables.

    Args:
        con: DuckDB connection after `run_empirical_etl` has populated `hybrid_stop_arrivals`.
        etl: Output from Module 1 (`run_empirical_etl`).
        include_holidays: If False (default), strictly excludes weekends and Bulgarian holidays.
        min_route_observations: Minimum stop-arrival observations required to include a route.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    all_rt_dates = sorted(etl.rt_telemetry.rt_service_dates)
    normal_weekdays = [d for d in all_rt_dates if is_normal_weekday(d)]
    excluded_dates = [d for d in all_rt_dates if not is_normal_weekday(d)]
    selected_dates = all_rt_dates if include_holidays else normal_weekdays

    has_hybrid = _table_or_view_exists(con, "hybrid_stop_arrivals")
    has_vp = _table_or_view_exists(con, "rt_vehicle_positions")

    if (
        not include_holidays
        and etl.calibration_mode != "empirical_rt"
    ) or not selected_dates or not has_hybrid:
        return PunctualityDashboard(
            generated_at_utc=now_iso,
            has_empirical_data=False,
            calibration_mode=etl.calibration_mode,
            status_reason=etl.rt_telemetry.calibration_reason,
            included_service_dates=[],
            excluded_holiday_or_weekend_dates=excluded_dates,
            total_observations=0,
            distinct_trips=0,
            distinct_routes=0,
            capture_span_hours=0.0,
        )

    date_sql = ", ".join(f"'{d}'" for d in selected_dates)

    # Create filtered empirical view for surface routes (Metro does not publish live GPS/RT delays)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP VIEW emp_punctuality_events AS
        SELECT
            CAST(h.service_date AS VARCHAR) AS service_date,
            h.trip_id,
            h.route_id,
            COALESCE(r.route_short_name, h.route_id) AS route_short_name,
            CAST(COALESCE(r.route_type, 3) AS INTEGER) AS route_type,
            h.stop_id,
            h.stop_sequence,
            h.sched_arrival_sec,
            h.actual_arrival_sec,
            h.delay_sec,
            h.hour_bin
        FROM hybrid_stop_arrivals h
        LEFT JOIN routes r ON r.route_id = h.route_id
        WHERE CAST(h.service_date AS VARCHAR) IN ({date_sql})
          AND COALESCE(CAST(r.route_type AS INTEGER), 3) != 1
        """
    )

    counts = con.execute(
        """
        SELECT
            COUNT(*) AS obs,
            COUNT(DISTINCT trip_id) AS trips,
            COUNT(DISTINCT route_id) AS routes
        FROM emp_punctuality_events
        """
    ).fetchone()
    total_obs = int(counts[0] or 0) if counts else 0
    total_trips = int(counts[1] or 0) if counts else 0
    total_routes = int(counts[2] or 0) if counts else 0

    if total_obs == 0:
        return PunctualityDashboard(
            generated_at_utc=now_iso,
            has_empirical_data=False,
            calibration_mode=etl.calibration_mode,
            status_reason="No valid empirical surface stop-arrival observations matched the selected weekday dates.",
            included_service_dates=[],
            excluded_holiday_or_weekend_dates=excluded_dates,
            total_observations=0,
            distinct_trips=0,
            distinct_routes=0,
            capture_span_hours=0.0,
        )

    # Compute total recorded weekday capture span in hours from VP (or arrival span fallback)
    capture_span_hours = 0.0
    if has_vp:
        span_row = con.execute(
            f"""
            SELECT COALESCE(SUM(day_sec), 0.0) / 3600.0
            FROM (
                SELECT
                    CAST(service_date AS VARCHAR) AS sd,
                    COALESCE(epoch(MAX(fetch_ts_utc)) - epoch(MIN(fetch_ts_utc)), 0.0) AS day_sec
                FROM rt_vehicle_positions
                WHERE NOT COALESCE(is_deleted, FALSE)
                  AND CAST(service_date AS VARCHAR) IN ({date_sql})
                GROUP BY 1
            )
            """
        ).fetchone()
        capture_span_hours = round(float(span_row[0] or 0.0), 2) if span_row else 0.0

    # Per-mode & per-route speed + occupancy telemetry from VP
    mode_speed_map: dict[int, float | None] = {}
    overall_speed: float | None = None
    route_vp_extra: dict[str, dict[str, float | None]] = {}

    if has_vp:
        ov_spd = con.execute(
            f"""
            SELECT AVG(CASE WHEN speed >= 0 AND speed < 140 THEN speed END)
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE)
              AND CAST(service_date AS VARCHAR) IN ({date_sql})
            """
        ).fetchone()
        if ov_spd and ov_spd[0] is not None:
            overall_speed = round(float(ov_spd[0]), 1)

        for rtype_val, spd_val in con.execute(
            f"""
            SELECT
                CAST(COALESCE(r.route_type, 3) AS INTEGER) AS route_type,
                AVG(CASE WHEN vp.speed >= 0 AND vp.speed < 140 THEN vp.speed END) AS mean_spd
            FROM rt_vehicle_positions vp
            LEFT JOIN routes r ON r.route_id = vp.route_id
            WHERE NOT COALESCE(vp.is_deleted, FALSE)
              AND CAST(vp.service_date AS VARCHAR) IN ({date_sql})
              AND COALESCE(CAST(r.route_type AS INTEGER), 3) != 1
            GROUP BY 1
            """
        ).fetchall():
            mode_speed_map[int(rtype_val)] = round(float(spd_val), 1) if spd_val is not None else None

        for rid, spd_val, crowd_val, standing_pct, cong_val in con.execute(
            f"""
            SELECT
                route_id,
                AVG(CASE WHEN speed >= 0 AND speed < 140 THEN speed END) AS mean_spd,
                AVG(CASE occupancy_status_id
                    WHEN 0 THEN 0.05
                    WHEN 1 THEN 0.25
                    WHEN 2 THEN 0.55
                    WHEN 3 THEN 0.80
                    WHEN 4 THEN 0.95
                    WHEN 5 THEN 1.00
                    WHEN 6 THEN 1.00
                    ELSE NULL END) AS crowd_score,
                100.0 * AVG(CASE
                    WHEN occupancy_status_id IN (3, 4, 5, 6) THEN 1.0
                    WHEN occupancy_status_id IN (0, 1, 2) THEN 0.0
                    ELSE NULL END) AS standing_pct,
                AVG(CASE congestion_level_id
                    WHEN 1 THEN 0.00
                    WHEN 2 THEN 0.45
                    WHEN 3 THEN 0.75
                    WHEN 4 THEN 1.00
                    ELSE NULL END) AS cong_score
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE)
              AND route_id IS NOT NULL
              AND CAST(service_date AS VARCHAR) IN ({date_sql})
            GROUP BY route_id
            """
        ).fetchall():
            route_vp_extra[str(rid)] = {
                "mean_speed_kmh": round(float(spd_val), 1) if spd_val is not None else None,
                "crowding_score": round(float(crowd_val), 3) if crowd_val is not None else None,
                "standing_or_full_pct": round(float(standing_pct), 1) if standing_pct is not None else None,
                "congestion_score": round(float(cong_val), 3) if cong_val is not None else None,
            }

    def _agg_mode_summary(where_clause: str, mode_name: str, mean_spd: float | None) -> ModePunctualitySummary | None:
        row = con.execute(
            f"""
            SELECT
                COUNT(*) AS obs,
                COUNT(DISTINCT trip_id) AS trips,
                COUNT(DISTINCT route_id) AS routes,
                SUM(CASE WHEN delay_sec < {EARLY_LT_SEC} THEN 1 ELSE 0 END) AS early_n,
                SUM(CASE WHEN delay_sec >= {EARLY_LT_SEC} AND delay_sec <= {ON_TIME_MAX_SEC} THEN 1 ELSE 0 END) AS on_time_n,
                SUM(CASE WHEN delay_sec > {ON_TIME_MAX_SEC} AND delay_sec <= {SLIGHTLY_LATE_MAX_SEC} THEN 1 ELSE 0 END) AS sl_n,
                SUM(CASE WHEN delay_sec > {SLIGHTLY_LATE_MAX_SEC} AND delay_sec <= {VERY_LATE_MAX_SEC} THEN 1 ELSE 0 END) AS vl_n,
                SUM(CASE WHEN delay_sec > {VERY_LATE_MAX_SEC} THEN 1 ELSE 0 END) AS sev_n,
                AVG(delay_sec) AS mean_d,
                PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY delay_sec) AS p50_d,
                PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY delay_sec) AS p90_d
            FROM emp_punctuality_events
            WHERE {where_clause}
            """
        ).fetchone()
        if not row or not row[0]:
            return None
        obs = int(row[0])
        early_n, on_n, sl_n, vl_n, sev_n = int(row[3]), int(row[4]), int(row[5]), int(row[6]), int(row[7])
        return ModePunctualitySummary(
            mode=mode_name,
            observations=obs,
            distinct_trips=int(row[1]),
            distinct_routes=int(row[2]),
            early_pct=_pct(early_n, obs),
            on_time_pct=_pct(on_n, obs),
            slightly_late_pct=_pct(sl_n, obs),
            very_late_pct=_pct(vl_n, obs),
            severely_late_pct=_pct(sev_n, obs),
            late_over_3m_pct=_pct(sl_n + vl_n + sev_n, obs),
            late_over_5m_pct=_pct(vl_n + sev_n, obs),
            mean_delay_s=round(float(row[8] or 0.0), 1),
            p50_delay_s=round(float(row[9] or 0.0), 1),
            p90_delay_s=round(float(row[10] or 0.0), 1),
            mean_speed_kmh=mean_spd,
        )

    overall_summary = _agg_mode_summary("TRUE", "All", overall_speed)

    by_mode: list[ModePunctualitySummary] = []
    for rtype_code, mode_label in ((3, "Bus"), (0, "Tram"), (11, "Trolleybus")):
        ms = _agg_mode_summary(f"route_type = {rtype_code}", mode_label, mode_speed_map.get(rtype_code))
        if ms is not None:
            by_mode.append(ms)

    # Hour-by-hour curve (05:00 to 23:00)
    hour_rows = con.execute(
        f"""
        SELECT
            hour_bin,
            COUNT(*) AS obs,
            AVG(delay_sec) AS mean_d,
            PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY delay_sec) AS p50_d,
            PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY delay_sec) AS p90_d,
            100.0 * AVG(CASE WHEN delay_sec > {ON_TIME_MAX_SEC} THEN 1.0 ELSE 0.0 END) AS late3_pct,
            100.0 * AVG(CASE WHEN delay_sec > {SLIGHTLY_LATE_MAX_SEC} THEN 1.0 ELSE 0.0 END) AS late5_pct,
            AVG(CASE WHEN route_type = 3 THEN delay_sec END) AS bus_mean,
            AVG(CASE WHEN route_type = 0 THEN delay_sec END) AS tram_mean,
            AVG(CASE WHEN route_type = 11 THEN delay_sec END) AS trolley_mean
        FROM emp_punctuality_events
        WHERE hour_bin BETWEEN 5 AND 23
        GROUP BY hour_bin
        ORDER BY hour_bin
        """
    ).fetchall()

    by_hour: list[HourlyPunctualityPoint] = []
    for r in hour_rows:
        hr = int(r[0])
        by_hour.append(
            HourlyPunctualityPoint(
                hour=hr,
                label=f"{hr:02d}:00",
                observations=int(r[1]),
                mean_delay_s=round(float(r[2] or 0.0), 1),
                p50_delay_s=round(float(r[3] or 0.0), 1),
                p90_delay_s=round(float(r[4] or 0.0), 1),
                late_over_3m_pct=round(float(r[5] or 0.0), 1),
                late_over_5m_pct=round(float(r[6] or 0.0), 1),
                bus_mean_delay_s=round(float(r[7]), 1) if r[7] is not None else None,
                tram_mean_delay_s=round(float(r[8]), 1) if r[8] is not None else None,
                trolley_mean_delay_s=round(float(r[9]), 1) if r[9] is not None else None,
            )
        )

    # Day-of-week breakdown (Mon..Fri)
    day_rows = con.execute(
        f"""
        SELECT
            service_date,
            COUNT(*) AS obs,
            AVG(delay_sec) AS mean_d,
            PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY delay_sec) AS p90_d,
            100.0 * AVG(CASE WHEN delay_sec > {ON_TIME_MAX_SEC} THEN 1.0 ELSE 0.0 END) AS late3_pct
        FROM emp_punctuality_events
        GROUP BY service_date
        ORDER BY service_date
        """
    ).fetchall()

    wk_buckets: dict[int, list[tuple[int, float, float, float]]] = defaultdict(list)
    for sd, obs, mean_d, p90_d, late3 in day_rows:
        try:
            wd = datetime.strptime(format_iso_date(str(sd)), "%Y-%m-%d").weekday()
        except ValueError:
            continue
        if wd in WEEKDAY_NAMES:
            wk_buckets[wd].append((int(obs), float(mean_d or 0.0), float(p90_d or 0.0), float(late3 or 0.0)))

    by_weekday: list[WeekdayPunctualityPoint] = []
    for wd in sorted(wk_buckets.keys()):
        entries = wk_buckets[wd]
        tot_w = sum(x[0] for x in entries) or 1
        en_name, bg_name = WEEKDAY_NAMES[wd]
        by_weekday.append(
            WeekdayPunctualityPoint(
                weekday_idx=wd,
                weekday_en=en_name,
                weekday_bg=bg_name,
                days_observed=len(entries),
                observations=sum(x[0] for x in entries),
                mean_delay_s=round(sum(x[0] * x[1] for x in entries) / tot_w, 1),
                p90_delay_s=round(sum(x[0] * x[2] for x in entries) / tot_w, 1),
                late_over_3m_pct=round(sum(x[0] * x[3] for x in entries) / tot_w, 1),
            )
        )

    # Stop-by-stop delay buildup per route (pick most-observed direction per route)
    stop_buildup_map: dict[str, list[StopDelayPoint]] = defaultdict(list)
    has_active_trips = _table_or_view_exists(con, "active_trips")
    dir_join = "LEFT JOIN active_trips t ON t.trip_id = e.trip_id" if has_active_trips else ""
    dir_col = "COALESCE(t.direction_id, 0)" if has_active_trips else "0"

    buildup_rows = con.execute(
        f"""
        WITH per_dir AS (
            SELECT
                e.route_id,
                {dir_col} AS direction_id,
                COUNT(*) AS dir_obs,
                AVG(e.delay_sec) AS dir_mean_d
            FROM emp_punctuality_events e
            {dir_join}
            GROUP BY 1, 2
        ),
        best_dir AS (
            SELECT
                route_id,
                direction_id,
                ROW_NUMBER() OVER (PARTITION BY route_id ORDER BY dir_obs DESC, dir_mean_d DESC) AS rn
            FROM per_dir
        )
        SELECT
            e.route_id,
            e.stop_sequence,
            e.stop_id,
            COALESCE(s.stop_name_bg, e.stop_id) AS name_bg,
            COALESCE(s.stop_name_en, e.stop_id) AS name_en,
            COUNT(*) AS obs,
            AVG(e.delay_sec) AS mean_d,
            PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY e.delay_sec) AS p90_d
        FROM emp_punctuality_events e
        {dir_join}
        JOIN best_dir bd
          ON bd.route_id = e.route_id
         AND bd.direction_id = {dir_col}
         AND bd.rn = 1
        LEFT JOIN stops_enriched s ON s.stop_id = e.stop_id
        GROUP BY 1, 2, 3, 4, 5
        HAVING COUNT(*) >= 2
        ORDER BY e.route_id, e.stop_sequence
        """
    ).fetchall()

    for rid, seq, sid, n_bg, n_en, obs, mean_d, p90_d in buildup_rows:
        stop_buildup_map[str(rid)].append(
            StopDelayPoint(
                stop_sequence=int(seq),
                stop_id=str(sid),
                stop_name_bg=str(n_bg),
                stop_name_en=str(n_en),
                observations=int(obs),
                mean_delay_s=round(float(mean_d or 0.0), 1),
                p90_delay_s=round(float(p90_d or 0.0), 1),
            )
        )

    # Per-route leaderboard
    route_rows = con.execute(
        f"""
        SELECT
            route_id,
            MIN(route_short_name) AS short_name,
            MIN(route_type) AS route_type,
            COUNT(*) AS obs,
            COUNT(DISTINCT trip_id) AS trips,
            SUM(CASE WHEN delay_sec < {EARLY_LT_SEC} THEN 1 ELSE 0 END) AS early_n,
            SUM(CASE WHEN delay_sec >= {EARLY_LT_SEC} AND delay_sec <= {ON_TIME_MAX_SEC} THEN 1 ELSE 0 END) AS on_time_n,
            SUM(CASE WHEN delay_sec > {ON_TIME_MAX_SEC} AND delay_sec <= {SLIGHTLY_LATE_MAX_SEC} THEN 1 ELSE 0 END) AS sl_n,
            SUM(CASE WHEN delay_sec > {SLIGHTLY_LATE_MAX_SEC} AND delay_sec <= {VERY_LATE_MAX_SEC} THEN 1 ELSE 0 END) AS vl_n,
            SUM(CASE WHEN delay_sec > {VERY_LATE_MAX_SEC} THEN 1 ELSE 0 END) AS sev_n,
            AVG(delay_sec) AS mean_d,
            PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY delay_sec) AS p50_d,
            PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY delay_sec) AS p90_d,
            AVG(CASE WHEN hour_bin IN (7, 8, 9) THEN delay_sec END) AS am_d,
            AVG(CASE WHEN hour_bin BETWEEN 10 AND 15 THEN delay_sec END) AS mid_d,
            AVG(CASE WHEN hour_bin IN (17, 18, 19) THEN delay_sec END) AS pm_d
        FROM emp_punctuality_events
        GROUP BY route_id
        HAVING COUNT(*) >= {int(min_route_observations)}
        ORDER BY (1.0 * (SUM(CASE WHEN delay_sec > {ON_TIME_MAX_SEC} THEN 1 ELSE 0 END)) / COUNT(*)) DESC, AVG(delay_sec) DESC
        """
    ).fetchall()

    routes_out: list[RoutePunctualityEntry] = []
    for r in route_rows:
        rid = str(r[0])
        short = str(r[1])
        rtype = int(r[2])
        obs = int(r[3])
        trips = int(r[4])
        early_n, on_n, sl_n, vl_n, sev_n = int(r[5]), int(r[6]), int(r[7]), int(r[8]), int(r[9])
        late3_pct = _pct(sl_n + vl_n + sev_n, obs)
        late5_pct = _pct(vl_n + sev_n, obs)
        vp_ext = route_vp_extra.get(rid, {})
        crowd_s = vp_ext.get("crowding_score")
        standing_pct = vp_ext.get("standing_or_full_pct")
        # Composite pain index (0..100): combines empirical lateness (>3m) with empirical crowding
        pain_idx: float | None = None
        if crowd_s is not None:
            pain_idx = round(min(100.0, late3_pct * (0.55 + 0.75 * crowd_s)), 1)

        routes_out.append(
            RoutePunctualityEntry(
                route_id=rid,
                route_short_name=short,
                route_label=format_route_label(short, rtype),
                mode=route_type_to_mode(rtype),
                observations=obs,
                distinct_trips=trips,
                early_pct=_pct(early_n, obs),
                on_time_pct=_pct(on_n, obs),
                slightly_late_pct=_pct(sl_n, obs),
                very_late_pct=_pct(vl_n, obs),
                severely_late_pct=_pct(sev_n, obs),
                late_over_3m_pct=late3_pct,
                late_over_5m_pct=late5_pct,
                mean_delay_s=round(float(r[10] or 0.0), 1),
                p50_delay_s=round(float(r[11] or 0.0), 1),
                p90_delay_s=round(float(r[12] or 0.0), 1),
                am_mean_delay_s=round(float(r[13]), 1) if r[13] is not None else None,
                midday_mean_delay_s=round(float(r[14]), 1) if r[14] is not None else None,
                pm_mean_delay_s=round(float(r[15]), 1) if r[15] is not None else None,
                mean_speed_kmh=vp_ext.get("mean_speed_kmh"),
                crowding_score=crowd_s,
                standing_or_full_pct=standing_pct,
                congestion_score=vp_ext.get("congestion_score"),
                pain_index=pain_idx,
                stop_buildup=stop_buildup_map.get(rid, [])[:45],
            )
        )

    bottlenecks = [s for s in etl.segment_audits if s.mode_tag == "empirical_rt"][:15]

    return PunctualityDashboard(
        generated_at_utc=now_iso,
        has_empirical_data=True,
        calibration_mode=etl.calibration_mode,
        status_reason=etl.rt_telemetry.calibration_reason,
        included_service_dates=selected_dates,
        excluded_holiday_or_weekend_dates=excluded_dates,
        total_observations=total_obs,
        distinct_trips=total_trips,
        distinct_routes=total_routes,
        capture_span_hours=capture_span_hours,
        overall=overall_summary,
        by_mode=by_mode,
        by_hour=by_hour,
        by_weekday=by_weekday,
        routes=routes_out,
        top_bottleneck_segments=bottlenecks,
    )
