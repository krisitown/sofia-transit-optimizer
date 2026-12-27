"""Module 1: DuckDB Empirical ETL for Sofia GTFS & GTFS-RT Parquet Lakes.

Loads static GTFS (`static/YYYY-MM-DD/gtfs.zip`) and Hive-partitioned GTFS-RT
Parquet telemetry (`realtime/{vehicle_positions,trip_updates,alerts}`),
reconstructs hybrid actual stop arrival events, summarizes live crowding and
congestion signals, and audits scheduled vs. empirical/calibrated inter-stop
running times.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from sofia_optimizer.gtfs_utils import (
    format_iso_date,
    format_route_label,
    route_type_to_mode,
)
from sofia_optimizer.models import (
    CalibrationMode,
    ETLResult,
    RouteDelayPrior,
    RouteTelemetryStats,
    RtTelemetrySummary,
    SegmentRuntimeAudit,
    TelemetryBucket,
)

# GTFS-RT occupancy_status (0..7) mapped to normalized crowding intensity [0, 1]
OCCUPANCY_WEIGHTS: dict[int, float] = {
    0: 0.05,  # EMPTY
    1: 0.25,  # MANY_SEATS_AVAILABLE
    2: 0.55,  # FEW_SEATS_AVAILABLE
    3: 0.80,  # STANDING_ROOM_ONLY
    4: 0.95,  # CRUSHED_STANDING_ROOM_ONLY
    5: 1.00,  # FULL
    6: 1.00,  # NOT_ACCEPTING_PASSENGERS
}

# GTFS-RT congestion_level (0..4) mapped to normalized congestion severity [0, 1]
CONGESTION_WEIGHTS: dict[int, float] = {
    1: 0.00,  # RUNNING_SMOOTHLY
    2: 0.45,  # STOP_AND_GO
    3: 0.75,  # CONGESTION
    4: 1.00,  # SEVERE_CONGESTION
}

MAX_VALID_DELAY_SEC = 180 * 60       # 180 min outlier guard
TU_FALLBACK_WINDOW_SEC = 30 * 60     # +-30 min window for trip_updates fallback
MIN_EMPIRICAL_RUSH_TRIPS = 50        # threshold for switching to mode="empirical_rt"
MIN_EMPIRICAL_SPAN_MINUTES = 45.0    # minimum continuous capture span for empirical_rt


def _list_parquet_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(
        p for p in root.rglob("*.parquet") if p.is_file() and not p.name.startswith(".")
    )


def _register_rt_feed(
    con: duckdb.DuckDBPyConnection,
    realtime_dir: Path,
    feed_name: str,
) -> int:
    feed_dir = realtime_dir / feed_name
    files = _list_parquet_files(feed_dir)
    if not files:
        return 0
    glob_pattern = str(feed_dir / "**" / "*.parquet")
    con.read_parquet(glob_pattern, hive_partitioning=True).create_view(f"rt_{feed_name}")
    return len(files)


def _buckets_from_rows(rows: list[tuple[Any, Any, int]], total: int) -> list[TelemetryBucket]:
    buckets: list[TelemetryBucket] = []
    denom = max(total, 1)
    for code, label, cnt in rows:
        buckets.append(
            TelemetryBucket(
                code=int(code) if code is not None else None,
                label=str(label) if label is not None else "UNKNOWN",
                count=int(cnt),
                share_pct=round(100.0 * int(cnt) / denom, 2),
            )
        )
    return buckets


def _detect_empirical_sufficiency(
    con: duckdb.DuckDBPyConnection,
    has_vp: bool,
    has_tu: bool,
    vp_span_minutes: float,
    rt_dates: list[str],
    rush_arrival_trips: int,
) -> tuple[CalibrationMode, str]:
    """Decide whether captured RT data suffices for `empirical_rt` or falls back to `dry_run_calibrated`."""
    if not has_vp and not has_tu:
        return (
            "dry_run_calibrated",
            "No realtime Parquet telemetry found; using Sofia mode-calibrated weekday rush-hour delay priors.",
        )

    # Check if any RT capture date is a non-holiday weekday with sufficient rush-hour coverage
    weekday_rt_dates = []
    for ds in rt_dates:
        try:
            dt = datetime.strptime(format_iso_date(ds), "%Y-%m-%d").date()
            if dt.weekday() < 5:
                weekday_rt_dates.append(ds)
        except ValueError:
            continue

    if (
        weekday_rt_dates
        and vp_span_minutes >= MIN_EMPIRICAL_SPAN_MINUTES
        and rush_arrival_trips >= MIN_EMPIRICAL_RUSH_TRIPS
    ):
        return (
            "empirical_rt",
            (
                f"Empirical RT telemetry spans {vp_span_minutes:.1f} min across "
                f"{len(weekday_rt_dates)} weekday(s) with {rush_arrival_trips:,} rush-hour trip observations."
            ),
        )

    reasons: list[str] = []
    if not weekday_rt_dates:
        reasons.append(f"RT dates {rt_dates or ['none']} are weekend/holiday captures")
    if vp_span_minutes < MIN_EMPIRICAL_SPAN_MINUTES:
        reasons.append(f"capture span is {vp_span_minutes:.1f} min (< {MIN_EMPIRICAL_SPAN_MINUTES:.0f} min)")
    if rush_arrival_trips < MIN_EMPIRICAL_RUSH_TRIPS:
        reasons.append(f"{rush_arrival_trips} rush-hour observed trips (< {MIN_EMPIRICAL_RUSH_TRIPS})")

    return (
        "dry_run_calibrated",
        (
            "Using Sofia mode & live-congestion-calibrated weekday rush-hour priors ("
            + "; ".join(reasons)
            + "), enriched with real live occupancy_status and congestion_level telemetry."
        ),
    )


def run_empirical_etl(
    con: duckdb.DuckDBPyConnection,
    gtfs_zip_path: Path,
    static_snapshot_date: str | None,
    target_service_date: str,
    data_dir: Path | None = None,
) -> ETLResult:
    """Run Module 1 ETL over already-loaded DuckDB GTFS tables and optional RT Parquet lake.

    Expects `stops_enriched`, `routes`, `trips`, `stop_times`, `active_trips`, and
    `active_stop_times` to already exist in `con`.
    """
    realtime_dir = (data_dir / "realtime") if data_dir is not None else None
    has_vp = False
    has_tu = False
    has_al = False

    if realtime_dir is not None and realtime_dir.is_dir():
        has_vp = _register_rt_feed(con, realtime_dir, "vehicle_positions") > 0
        has_tu = _register_rt_feed(con, realtime_dir, "trip_updates") > 0
        has_al = _register_rt_feed(con, realtime_dir, "alerts") > 0

    vp_rows = 0
    vp_vehicles = 0
    vp_trips = 0
    vp_routes = 0
    vp_span_min = 0.0
    occ_buckets: list[TelemetryBucket] = []
    cong_buckets: list[TelemetryBucket] = []
    status_buckets: list[TelemetryBucket] = []
    occ_populated_pct = 0.0
    cong_populated_pct = 0.0
    speed_quantiles: dict[str, float] = {}
    rt_dates_set: set[str] = set()

    if has_vp:
        row = con.execute(
            """
            SELECT
                COUNT(*) AS rows,
                COUNT(DISTINCT vehicle_id) AS vehicles,
                COUNT(DISTINCT trip_id) AS trips,
                COUNT(DISTINCT route_id) AS routes,
                COALESCE(epoch(MAX(fetch_ts_utc)) - epoch(MIN(fetch_ts_utc)), 0.0) / 60.0 AS span_min
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE)
            """
        ).fetchall()[0]
        vp_rows, vp_vehicles, vp_trips, vp_routes, vp_span_min = (
            int(row[0]),
            int(row[1]),
            int(row[2]),
            int(row[3]),
            round(float(row[4] or 0.0), 2),
        )

        for (dval,) in con.execute(
            "SELECT DISTINCT CAST(service_date AS VARCHAR) FROM rt_vehicle_positions WHERE service_date IS NOT NULL"
        ).fetchall():
            rt_dates_set.add(str(dval))

        occ_rows = con.execute(
            """
            SELECT occupancy_status_id, COALESCE(occupancy_status, 'NULL') AS label, COUNT(*) AS cnt
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE)
            GROUP BY 1, 2
            ORDER BY cnt DESC
            """
        ).fetchall()
        occ_buckets = _buckets_from_rows(occ_rows, vp_rows)
        occ_pop = sum(
            int(cnt) for code, label, cnt in occ_rows
            if code is not None and int(code) in OCCUPANCY_WEIGHTS
        )
        occ_populated_pct = round(100.0 * occ_pop / max(vp_rows, 1), 2)

        cong_rows = con.execute(
            """
            SELECT congestion_level_id, COALESCE(congestion_level, 'NULL') AS label, COUNT(*) AS cnt
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE)
            GROUP BY 1, 2
            ORDER BY cnt DESC
            """
        ).fetchall()
        cong_buckets = _buckets_from_rows(cong_rows, vp_rows)
        cong_pop = sum(
            int(cnt) for code, label, cnt in cong_rows
            if code is not None and int(code) in CONGESTION_WEIGHTS
        )
        cong_populated_pct = round(100.0 * cong_pop / max(vp_rows, 1), 2)

        status_rows = con.execute(
            """
            SELECT current_status_id, COALESCE(current_status, 'NULL') AS label, COUNT(*) AS cnt
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE)
            GROUP BY 1, 2
            ORDER BY cnt DESC
            """
        ).fetchall()
        status_buckets = _buckets_from_rows(status_rows, vp_rows)

        spd = con.execute(
            """
            SELECT
                MIN(speed),
                PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY speed),
                PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY speed),
                PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY speed),
                PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY speed),
                MAX(speed),
                AVG(speed)
            FROM rt_vehicle_positions
            WHERE speed IS NOT NULL AND speed >= 0 AND speed < 140
            """
        ).fetchall()[0]
        if spd and spd[0] is not None:
            speed_quantiles = {
                "min": round(float(spd[0]), 1),
                "p25": round(float(spd[1]), 1),
                "p50": round(float(spd[2]), 1),
                "p75": round(float(spd[3]), 1),
                "p95": round(float(spd[4]), 1),
                "max": round(float(spd[5]), 1),
                "mean": round(float(spd[6]), 1),
            }

    alerts_rows = 0
    if has_al:
        alerts_rows = int(con.execute("SELECT COUNT(*) FROM rt_alerts").fetchall()[0][0])

    # Static stop_times seconds table (all trips in gtfs.zip, so RT captured on ANY date joins cleanly!)
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE all_static_st AS
        SELECT
            st.trip_id,
            t.route_id,
            st.stop_id,
            CAST(st.stop_sequence AS INTEGER) AS stop_sequence,
            CAST(split_part(st.arrival_time, ':', 1) AS INTEGER) * 3600
              + CAST(split_part(st.arrival_time, ':', 2) AS INTEGER) * 60
              + CAST(split_part(st.arrival_time, ':', 3) AS INTEGER) AS sched_arrival_sec
        FROM stop_times st
        JOIN trips t ON t.trip_id = st.trip_id
        """
    )

    tu_rows = 0
    tu_trips = 0
    tu_join_rate = 0.0
    tu_valid_rows = 0
    tu_p10 = tu_p50 = tu_p90 = tu_mean = None

    if has_tu:
        for (dval,) in con.execute(
            "SELECT DISTINCT CAST(service_date AS VARCHAR) FROM rt_trip_updates WHERE service_date IS NOT NULL"
        ).fetchall():
            rt_dates_set.add(str(dval))

        tu_base = con.execute(
            """
            SELECT COUNT(*), COUNT(DISTINCT trip_id)
            FROM rt_trip_updates
            WHERE NOT COALESCE(is_deleted, FALSE)
            """
        ).fetchall()[0]
        tu_rows, tu_trips = int(tu_base[0]), int(tu_base[1])

        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE tu_joined AS
            WITH tu_raw AS (
                SELECT
                    CAST(service_date AS VARCHAR) AS service_date,
                    trip_id,
                    route_id,
                    stop_id,
                    fetch_ts_utc,
                    COALESCE(arrival_time_utc, departure_time_utc) AS obs_ts_utc,
                    epoch(COALESCE(arrival_time_utc, departure_time_utc))
                      - epoch(timezone('Europe/Sofia', CAST(CAST(service_date AS VARCHAR) || ' 00:00:00' AS TIMESTAMP)))
                      AS actual_sec
                FROM rt_trip_updates
                WHERE NOT COALESCE(is_deleted, FALSE)
                  AND trip_id IS NOT NULL
                  AND stop_id IS NOT NULL
                  AND COALESCE(arrival_time_utc, departure_time_utc) IS NOT NULL
            ),
            matched AS (
                SELECT
                    t.service_date,
                    t.trip_id,
                    COALESCE(t.route_id, s.route_id) AS route_id,
                    t.stop_id,
                    s.stop_sequence,
                    t.fetch_ts_utc,
                    t.actual_sec,
                    s.sched_arrival_sec,
                    (t.actual_sec - s.sched_arrival_sec) AS delay_sec,
                    ROW_NUMBER() OVER (
                        PARTITION BY t.service_date, t.trip_id, t.stop_id, t.fetch_ts_utc
                        ORDER BY ABS(t.actual_sec - s.sched_arrival_sec) ASC, s.stop_sequence ASC
                    ) AS dup_rn
                FROM tu_raw t
                JOIN all_static_st s ON s.trip_id = t.trip_id AND s.stop_id = t.stop_id
            )
            SELECT * FROM matched WHERE dup_rn = 1
            """
        )

        tu_stats = con.execute(
            f"""
            SELECT
                COUNT(*) AS joined_cnt,
                SUM(CASE WHEN ABS(delay_sec) <= {MAX_VALID_DELAY_SEC} THEN 1 ELSE 0 END) AS valid_cnt,
                PERCENTILE_CONT(0.10) WITHIN GROUP (ORDER BY delay_sec) FILTER (WHERE ABS(delay_sec) <= {MAX_VALID_DELAY_SEC}),
                PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY delay_sec) FILTER (WHERE ABS(delay_sec) <= {MAX_VALID_DELAY_SEC}),
                PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY delay_sec) FILTER (WHERE ABS(delay_sec) <= {MAX_VALID_DELAY_SEC}),
                AVG(delay_sec) FILTER (WHERE ABS(delay_sec) <= {MAX_VALID_DELAY_SEC})
            FROM tu_joined
            """
        ).fetchall()[0]
        joined_cnt = int(tu_stats[0] or 0)
        tu_valid_rows = int(tu_stats[1] or 0)
        tu_join_rate = round(100.0 * joined_cnt / max(tu_rows, 1), 2)
        if tu_valid_rows > 0:
            tu_p10 = round(float(tu_stats[2]), 1)
            tu_p50 = round(float(tu_stats[3]), 1)
            tu_p90 = round(float(tu_stats[4]), 1)
            tu_mean = round(float(tu_stats[5]), 1)

    # Reconstruct hybrid actual stop arrival events:
    # 1) Primary: GPS stop arrivals from vehicle_positions (STOPPED_AT or first stop_id transition)
    # 2) Fallback: Final trip_updates prediction within +-30 min of schedule
    # 3) Always filter |delay| > 180 min
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE hybrid_stop_arrivals (
            service_date VARCHAR,
            trip_id VARCHAR,
            route_id VARCHAR,
            stop_id VARCHAR,
            stop_sequence INTEGER,
            sched_arrival_sec DOUBLE,
            actual_arrival_sec DOUBLE,
            delay_sec DOUBLE,
            hour_bin INTEGER,
            source VARCHAR
        )
        """
    )

    if has_vp:
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE gps_stop_arrivals AS
            WITH ordered_vp AS (
                SELECT
                    CAST(service_date AS VARCHAR) AS service_date,
                    trip_id,
                    route_id,
                    stop_id,
                    current_status_id,
                    COALESCE(vehicle_ts_utc, fetch_ts_utc) AS obs_ts_utc,
                    LEAD(stop_id) OVER (
                        PARTITION BY CAST(service_date AS VARCHAR), trip_id
                        ORDER BY COALESCE(vehicle_ts_utc, fetch_ts_utc) ASC, fetch_ts_utc ASC
                    ) AS next_stop_id
                FROM rt_vehicle_positions
                WHERE NOT COALESCE(is_deleted, FALSE)
                  AND trip_id IS NOT NULL
                  AND stop_id IS NOT NULL
            ),
            arrival_events AS (
                SELECT
                    service_date,
                    trip_id,
                    route_id,
                    stop_id,
                    MIN(obs_ts_utc) AS arrival_ts_utc
                FROM ordered_vp
                WHERE current_status_id = 1
                   OR (next_stop_id IS NOT NULL AND next_stop_id != stop_id)
                GROUP BY service_date, trip_id, route_id, stop_id
            ),
            converted AS (
                SELECT
                    a.service_date,
                    a.trip_id,
                    COALESCE(a.route_id, s.route_id) AS route_id,
                    a.stop_id,
                    s.stop_sequence,
                    CAST(s.sched_arrival_sec AS DOUBLE) AS sched_arrival_sec,
                    CAST(
                        epoch(a.arrival_ts_utc)
                        - epoch(timezone('Europe/Sofia', CAST(a.service_date || ' 00:00:00' AS TIMESTAMP)))
                        AS DOUBLE
                    ) AS actual_arrival_sec
                FROM arrival_events a
                JOIN all_static_st s ON s.trip_id = a.trip_id AND s.stop_id = a.stop_id
            ),
            dedup AS (
                SELECT
                    *,
                    (actual_arrival_sec - sched_arrival_sec) AS delay_sec,
                    ROW_NUMBER() OVER (
                        PARTITION BY service_date, trip_id, stop_id
                        ORDER BY ABS(actual_arrival_sec - sched_arrival_sec) ASC
                    ) AS rn
                FROM converted
            )
            SELECT
                service_date,
                trip_id,
                route_id,
                stop_id,
                stop_sequence,
                sched_arrival_sec,
                actual_arrival_sec,
                delay_sec,
                CAST(FLOOR(sched_arrival_sec / 3600.0) AS INTEGER) % 24 AS hour_bin,
                'gps' AS source
            FROM dedup
            WHERE rn = 1 AND ABS(delay_sec) <= {MAX_VALID_DELAY_SEC}
            """
        )
        con.execute("INSERT INTO hybrid_stop_arrivals SELECT * FROM gps_stop_arrivals")

    if has_tu:
        con.execute(
            f"""
            INSERT INTO hybrid_stop_arrivals
            WITH final_tu AS (
                SELECT
                    service_date,
                    trip_id,
                    route_id,
                    stop_id,
                    stop_sequence,
                    CAST(sched_arrival_sec AS DOUBLE) AS sched_arrival_sec,
                    CAST(arg_max(actual_sec, fetch_ts_utc) AS DOUBLE) AS actual_arrival_sec
                FROM tu_joined
                GROUP BY service_date, trip_id, route_id, stop_id, stop_sequence, sched_arrival_sec
            )
            SELECT
                f.service_date,
                f.trip_id,
                f.route_id,
                f.stop_id,
                f.stop_sequence,
                f.sched_arrival_sec,
                f.actual_arrival_sec,
                (f.actual_arrival_sec - f.sched_arrival_sec) AS delay_sec,
                CAST(FLOOR(f.sched_arrival_sec / 3600.0) AS INTEGER) % 24 AS hour_bin,
                'trip_updates' AS source
            FROM final_tu f
            LEFT JOIN hybrid_stop_arrivals h
              ON h.service_date = f.service_date
             AND h.trip_id = f.trip_id
             AND h.stop_id = f.stop_id
             AND h.stop_sequence = f.stop_sequence
            WHERE h.trip_id IS NULL
              AND ABS(f.actual_arrival_sec - f.sched_arrival_sec) <= {TU_FALLBACK_WINDOW_SEC}
              AND ABS(f.actual_arrival_sec - f.sched_arrival_sec) <= {MAX_VALID_DELAY_SEC}
            """
        )

    hybrid_counts = con.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN source = 'gps' THEN 1 ELSE 0 END), 0) AS gps_cnt,
            COALESCE(SUM(CASE WHEN source = 'trip_updates' THEN 1 ELSE 0 END), 0) AS tu_cnt,
            COUNT(DISTINCT CASE WHEN hour_bin IN (7, 8, 9, 17, 18, 19) THEN trip_id END) AS rush_trips
        FROM hybrid_stop_arrivals
        """
    ).fetchall()[0]
    hybrid_total = int(hybrid_counts[0])
    hybrid_gps = int(hybrid_counts[1])
    hybrid_tu = int(hybrid_counts[2])
    rush_arrival_trips = int(hybrid_counts[3])

    rt_dates = sorted(rt_dates_set)
    calibration_mode, calibration_reason = _detect_empirical_sufficiency(
        con=con,
        has_vp=has_vp,
        has_tu=has_tu,
        vp_span_minutes=vp_span_min,
        rt_dates=rt_dates,
        rush_arrival_trips=rush_arrival_trips,
    )

    # Aggregate per-route telemetry stats (live crowding, congestion, speed, delay)
    route_meta_rows = con.execute(
        """
        SELECT route_id, COALESCE(route_short_name, route_id), CAST(route_type AS INTEGER)
        FROM routes
        """
    ).fetchall()
    route_meta = {
        str(rid): (str(short), int(rtype))
        for rid, short, rtype in route_meta_rows
    }

    vp_route_map: dict[str, tuple[int, float | None, float, float]] = {}
    if has_vp:
        vp_r_rows = con.execute(
            """
            SELECT
                route_id,
                COUNT(*) AS obs,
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
                AVG(CASE congestion_level_id
                    WHEN 1 THEN 0.00
                    WHEN 2 THEN 0.45
                    WHEN 3 THEN 0.75
                    WHEN 4 THEN 1.00
                    ELSE NULL END) AS cong_score
            FROM rt_vehicle_positions
            WHERE NOT COALESCE(is_deleted, FALSE) AND route_id IS NOT NULL
            GROUP BY route_id
            """
        ).fetchall()
        for rid, obs, mean_spd, crowd_s, cong_s in vp_r_rows:
            vp_route_map[str(rid)] = (
                int(obs),
                round(float(mean_spd), 1) if mean_spd is not None else None,
                round(float(crowd_s), 3) if crowd_s is not None else 0.0,
                round(float(cong_s), 3) if cong_s is not None else 0.0,
            )

    delay_route_map: dict[str, tuple[int, float, float, float]] = {}
    if hybrid_total > 0:
        d_rows = con.execute(
            """
            SELECT
                route_id,
                COUNT(*) AS obs,
                AVG(delay_sec) AS mean_d,
                STDDEV_POP(delay_sec) AS std_d,
                PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY delay_sec) AS p90_d
            FROM hybrid_stop_arrivals
            WHERE route_id IS NOT NULL
            GROUP BY route_id
            """
        ).fetchall()
        for rid, obs, mean_d, std_d, p90_d in d_rows:
            delay_route_map[str(rid)] = (
                int(obs),
                round(float(mean_d or 0.0), 1),
                round(float(std_d or 0.0), 1),
                round(float(p90_d or 0.0), 1),
            )

    route_stats: dict[str, RouteTelemetryStats] = {}
    for rid in sorted(set(vp_route_map) | set(delay_route_map)):
        short, rtype = route_meta.get(rid, (rid, 3))
        vp_obs, mean_spd, crowd_s, cong_s = vp_route_map.get(rid, (0, None, 0.0, 0.0))
        tu_obs, mean_d, _std_d, p90_d = delay_route_map.get(rid, (0, 0.0, 0.0, 0.0))
        # Open-data crowding multiplier: 1.00 baseline up to 1.45 for standing-room/full routes
        crowd_mult = round(1.0 + 0.45 * crowd_s, 3) if vp_obs > 0 else 1.0
        route_stats[rid] = RouteTelemetryStats(
            route_id=rid,
            route_short_name=short,
            mode=route_type_to_mode(rtype),
            vp_observations=vp_obs,
            tu_observations=tu_obs,
            mean_speed_kmh=mean_spd,
            crowding_score=crowd_s,
            crowding_multiplier=crowd_mult,
            congestion_score=cong_s,
            observed_mean_delay_s=mean_d if tu_obs > 0 else None,
            observed_p90_delay_s=p90_d if tu_obs > 0 else None,
        )

    rt_telemetry = RtTelemetrySummary(
        has_realtime_data=has_vp or has_tu or has_al,
        calibration_mode=calibration_mode,
        calibration_reason=calibration_reason,
        rt_service_dates=rt_dates,
        vp_rows=vp_rows,
        vp_distinct_vehicles=vp_vehicles,
        vp_distinct_trips=vp_trips,
        vp_distinct_routes=vp_routes,
        vp_time_span_minutes=vp_span_min,
        tu_rows=tu_rows,
        tu_distinct_trips=tu_trips,
        tu_static_join_rate_pct=tu_join_rate,
        tu_valid_delay_rows=tu_valid_rows,
        tu_delay_p10_s=tu_p10,
        tu_delay_p50_s=tu_p50,
        tu_delay_p90_s=tu_p90,
        tu_delay_mean_s=tu_mean,
        alerts_rows=alerts_rows,
        occupancy_populated_pct=occ_populated_pct,
        congestion_populated_pct=cong_populated_pct,
        occupancy_distribution=occ_buckets,
        congestion_distribution=cong_buckets,
        current_status_distribution=status_buckets,
        speed_kmh_quantiles=speed_quantiles,
        hybrid_arrival_events_total=hybrid_total,
        hybrid_arrival_events_gps=hybrid_gps,
        hybrid_arrival_events_tu_fallback=hybrid_tu,
        route_stats=route_stats,
    )

    # Build route-level rush-hour delay priors & segment running-time audits
    route_delay_priors = _build_route_delay_priors(
        con=con,
        calibration_mode=calibration_mode,
        route_stats=route_stats,
        delay_route_map=delay_route_map,
    )
    segment_audits, flagged_drift_routes = _compute_running_time_audit(
        con=con,
        calibration_mode=calibration_mode,
        route_delay_priors=route_delay_priors,
    )

    return ETLResult(
        gtfs_zip_path=str(gtfs_zip_path),
        static_snapshot_date=static_snapshot_date,
        target_service_date=target_service_date,
        calibration_mode=calibration_mode,
        rt_telemetry=rt_telemetry,
        route_delay_priors=route_delay_priors,
        segment_audits=segment_audits,
        flagged_drift_routes=flagged_drift_routes,
    )


def _build_route_delay_priors(
    con: duckdb.DuckDBPyConnection,
    calibration_mode: CalibrationMode,
    route_stats: dict[str, RouteTelemetryStats],
    delay_route_map: dict[str, tuple[int, float, float, float]],
) -> dict[str, RouteDelayPrior]:
    """Build per-route stochastic rush-hour delay parameters (empirical or calibrated)."""
    active_route_rows = con.execute(
        """
        WITH trip_spans AS (
            SELECT
                trip_id,
                route_id,
                route_short_name,
                route_type,
                COUNT(*) AS n_stops,
                MAX(arrival_sec) - MIN(departure_sec) AS runtime_s
            FROM active_stop_times
            GROUP BY trip_id, route_id, route_short_name, route_type
        )
        SELECT
            route_id,
            MIN(route_short_name) AS route_short_name,
            MIN(route_type) AS route_type,
            AVG(n_stops) AS avg_stops,
            AVG(runtime_s) AS avg_runtime_s
        FROM trip_spans
        GROUP BY route_id
        ORDER BY route_id
        """
    ).fetchall()

    # Base rush-hour delay priors for Sofia surface modes (when empirical multi-day rush RT is absent)
    # Metro: high-reliability dedicated underground/elevated rail (zero drift, tiny 15s jitter)
    # Tram: partly segregated corridors -> moderate drift/jitter
    # Trolleybus: shared overhead lanes -> higher rush congestion drift
    # Bus: mixed traffic on Sofia boulevards -> highest rush congestion drift & variance
    mode_base: dict[int, tuple[float, float]] = {
        1: (0.0, 15.0),     # Metro
        0: (55.0, 65.0),    # Tram
        11: (90.0, 85.0),   # Trolleybus
        3: (105.0, 95.0),   # Bus
    }

    priors: dict[str, RouteDelayPrior] = {}
    for rid, short, rtype, avg_stops, avg_runtime_s in active_route_rows:
        rid_s = str(rid)
        short_s = str(short)
        rtype_i = int(rtype)
        stops_f = max(float(avg_stops or 15.0), 4.0)
        runtime_f = max(float(avg_runtime_s or 1500.0), 300.0)
        rstat = route_stats.get(rid_s)
        cong_score = rstat.congestion_score if rstat else 0.20
        crowd_mult = rstat.crowding_multiplier if rstat else 1.0
        sample_n = delay_route_map.get(rid_s, (0, 0.0, 0.0, 0.0))[0]

        if rtype_i == 1:
            mean_d, std_d = 0.0, 15.0
            drift_per_stop = 0.0
            src_mode: CalibrationMode = calibration_mode
        elif calibration_mode == "empirical_rt" and sample_n >= 20:
            _obs, obs_mean, obs_std, _obs_p90 = delay_route_map[rid_s]
            mean_d = max(0.0, min(obs_mean, 480.0))
            std_d = max(25.0, min(obs_std, 300.0))
            drift_per_stop = round(mean_d / max(stops_f - 1.0, 1.0), 2)
            src_mode = "empirical_rt"
        else:
            base_mu, base_sig = mode_base.get(rtype_i, (95.0, 90.0))
            # Scale slightly by route exposure (stop count & runtime) and live congestion telemetry
            exposure_scale = min(1.35, max(0.75, (stops_f / 22.0) ** 0.45))
            cong_scale = 0.88 + 0.52 * cong_score
            # If live off-peak delay already exceeded 45s on this route, nudge rush prior upward
            live_boost = 0.0
            if rstat and rstat.observed_mean_delay_s is not None and rstat.observed_mean_delay_s > 45.0:
                live_boost = min(45.0, 0.35 * (rstat.observed_mean_delay_s - 45.0))
            mean_d = round(base_mu * exposure_scale * cong_scale + live_boost, 1)
            std_d = round(base_sig * (0.90 + 0.30 * cong_score) * (exposure_scale ** 0.5), 1)
            drift_per_stop = round(mean_d / max(stops_f - 1.0, 1.0), 2)
            src_mode = "dry_run_calibrated"

        priors[rid_s] = RouteDelayPrior(
            route_id=rid_s,
            route_short_name=short_s,
            route_type=rtype_i,
            mode=route_type_to_mode(rtype_i),
            mean_delay_s=mean_d,
            std_delay_s=std_d,
            drift_s_per_stop=drift_per_stop,
            congestion_score=round(cong_score, 3),
            crowding_multiplier=crowd_mult,
            sample_size=sample_n,
            mode_tag=src_mode,
        )

    return priors


def _compute_running_time_audit(
    con: duckdb.DuckDBPyConnection,
    calibration_mode: CalibrationMode,
    route_delay_priors: dict[str, RouteDelayPrior],
) -> tuple[list[SegmentRuntimeAudit], list[dict[str, Any]]]:
    """Compute scheduled vs. empirical/calibrated inter-stop segment runtime realism audit."""
    audits: list[SegmentRuntimeAudit] = []

    if calibration_mode == "empirical_rt":
        rows = con.execute(
            """
            WITH seg_obs AS (
                SELECT
                    h1.route_id,
                    COALESCE(t.direction_id, 0) AS direction_id,
                    h1.stop_id AS from_stop_id,
                    h2.stop_id AS to_stop_id,
                    h1.hour_bin,
                    (h2.sched_arrival_sec - h1.sched_arrival_sec) AS sched_seg_s,
                    (h2.actual_arrival_sec - h1.actual_arrival_sec) AS emp_seg_s
                FROM hybrid_stop_arrivals h1
                JOIN hybrid_stop_arrivals h2
                  ON h2.service_date = h1.service_date
                 AND h2.trip_id = h1.trip_id
                 AND h2.stop_sequence = h1.stop_sequence + 1
                LEFT JOIN active_trips t ON t.trip_id = h1.trip_id
                WHERE (h2.sched_arrival_sec - h1.sched_arrival_sec) BETWEEN 15 AND 1200
                  AND (h2.actual_arrival_sec - h1.actual_arrival_sec) BETWEEN 10 AND 1800
            )
            SELECT
                o.route_id,
                COALESCE(r.route_short_name, o.route_id) AS route_short_name,
                CAST(COALESCE(r.route_type, 3) AS INTEGER) AS route_type,
                o.direction_id,
                o.from_stop_id,
                o.to_stop_id,
                s1.stop_name_bg,
                s1.stop_name_en,
                s2.stop_name_bg,
                s2.stop_name_en,
                o.hour_bin,
                AVG(o.sched_seg_s) AS avg_sched_s,
                AVG(o.emp_seg_s) AS avg_emp_s,
                AVG(o.emp_seg_s - o.sched_seg_s) AS avg_delta_s,
                PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY o.emp_seg_s - o.sched_seg_s) AS p90_delta_s,
                COUNT(*) AS n_obs
            FROM seg_obs o
            LEFT JOIN routes r ON r.route_id = o.route_id
            LEFT JOIN stops_enriched s1 ON s1.stop_id = o.from_stop_id
            LEFT JOIN stops_enriched s2 ON s2.stop_id = o.to_stop_id
            GROUP BY 1,2,3,4,5,6,7,8,9,10,11
            HAVING COUNT(*) >= 3
            ORDER BY avg_delta_s DESC
            LIMIT 250
            """
        ).fetchall()

        for row in rows:
            sched_s = round(float(row[11]), 1)
            emp_s = round(float(row[12]), 1)
            delta_s = round(float(row[13]), 1)
            p90_d = round(float(row[14]), 1)
            systematic = delta_s >= 15.0 and (delta_s / max(sched_s, 30.0)) >= 0.15
            audits.append(
                SegmentRuntimeAudit(
                    route_id=str(row[0]),
                    route_short_name=str(row[1]),
                    mode=route_type_to_mode(int(row[2])),
                    direction_id=int(row[3]),
                    from_stop_id=str(row[4]),
                    to_stop_id=str(row[5]),
                    from_stop_name_bg=str(row[6] or row[4]),
                    from_stop_name_en=str(row[7] or row[4]),
                    to_stop_name_bg=str(row[8] or row[5]),
                    to_stop_name_en=str(row[9] or row[5]),
                    hour_bin=int(row[10]),
                    scheduled_sec=sched_s,
                    empirical_sec=emp_s,
                    delta_sec=delta_s,
                    p90_delta_sec=p90_d,
                    n_observations=int(row[15]),
                    systematic_drift=systematic,
                    mode_tag="empirical_rt",
                )
            )
    else:
        # Calibrated dry-run segment audit: inspect actual scheduled rush-hour segments on Sofia's
        # surface routes and identify tight-scheduled / high-congestion segments where rush-hour
        # delay drift accumulates.
        seg_rows = con.execute(
            """
            WITH rush_segs AS (
                SELECT
                    s1.route_id,
                    s1.route_short_name,
                    s1.route_type,
                    s1.direction_id,
                    s1.stop_id AS from_stop_id,
                    s2.stop_id AS to_stop_id,
                    s1.stop_name_bg AS from_bg,
                    s1.stop_name_en AS from_en,
                    s2.stop_name_bg AS to_bg,
                    s2.stop_name_en AS to_en,
                    CAST(FLOOR(s1.departure_sec / 3600.0) AS INTEGER) AS hour_bin,
                    (s2.arrival_sec - s1.departure_sec) AS sched_seg_s,
                    6371000.0 * 2.0 * ASIN(SQRT(
                        POWER(SIN(RADIANS(s2.stop_lat - s1.stop_lat) / 2.0), 2)
                        + COS(RADIANS(s1.stop_lat)) * COS(RADIANS(s2.stop_lat))
                        * POWER(SIN(RADIANS(s2.stop_lon - s1.stop_lon) / 2.0), 2)
                    )) AS dist_m
                FROM active_stop_times s1
                JOIN active_stop_times s2
                  ON s2.trip_id = s1.trip_id AND s2.stop_sequence = s1.stop_sequence + 1
                WHERE s1.route_type != 1
                  AND (
                      s1.departure_sec BETWEEN 27000 AND 34200
                      OR s1.departure_sec BETWEEN 61200 AND 70200
                  )
                  AND (s2.arrival_sec - s1.departure_sec) BETWEEN 30 AND 900
            )
            SELECT
                route_id,
                route_short_name,
                route_type,
                direction_id,
                from_stop_id,
                to_stop_id,
                MIN(from_bg) AS from_bg,
                MIN(from_en) AS from_en,
                MIN(to_bg) AS to_bg,
                MIN(to_en) AS to_en,
                8 AS hour_bin,
                AVG(sched_seg_s) AS avg_sched_s,
                AVG(dist_m) AS avg_dist_m,
                COUNT(*) AS n_trips
            FROM rush_segs
            GROUP BY 1,2,3,4,5,6
            HAVING COUNT(*) >= 6
            """
        ).fetchall()

        scored_segments: list[tuple[float, SegmentRuntimeAudit]] = []
        for row in seg_rows:
            rid = str(row[0])
            prior = route_delay_priors.get(rid)
            if prior is None:
                continue
            sched_s = float(row[11])
            dist_m = max(float(row[12] or 0.0), 100.0)
            # Implied scheduled segment speed (km/h); very aggressive scheduled speeds (>24 km/h
            # on urban surface buses/trolleys) experience heavier rush-hour runtime overrun.
            sched_kmh = (dist_m / max(sched_s, 1.0)) * 3.6
            aggressiveness = max(0.0, (sched_kmh - 19.0) / 18.0)
            seg_share = max(0.06, min(0.28, sched_s / 600.0))
            est_delta = round(
                prior.drift_s_per_stop * (1.0 + 1.4 * aggressiveness) * (1.0 + 0.6 * prior.congestion_score)
                + 8.0 * aggressiveness * seg_share * 4.0,
                1,
            )
            est_p90 = round(est_delta * 1.9 + 6.0, 1)
            systematic = est_delta >= 12.0 and (est_delta / max(sched_s, 30.0)) >= 0.10
            audit = SegmentRuntimeAudit(
                route_id=rid,
                route_short_name=str(row[1]),
                mode=route_type_to_mode(int(row[2])),
                direction_id=int(row[3]),
                from_stop_id=str(row[4]),
                to_stop_id=str(row[5]),
                from_stop_name_bg=str(row[6] or row[4]),
                from_stop_name_en=str(row[7] or row[4]),
                to_stop_name_bg=str(row[8] or row[5]),
                to_stop_name_en=str(row[9] or row[5]),
                hour_bin=int(row[10]),
                scheduled_sec=round(sched_s, 1),
                empirical_sec=round(sched_s + est_delta, 1),
                delta_sec=est_delta,
                p90_delta_sec=est_p90,
                n_observations=int(row[13]),
                systematic_drift=systematic,
                mode_tag="dry_run_calibrated",
            )
            scored_segments.append((est_delta, audit))

        scored_segments.sort(key=lambda item: item[0], reverse=True)
        audits = [item[1] for item in scored_segments[:250]]

    # Summarize top routes with systematic rush-hour delay drift
    flagged_routes: list[dict[str, Any]] = []
    for prior in sorted(
        (p for p in route_delay_priors.values() if p.route_type != 1),
        key=lambda p: p.mean_delay_s,
        reverse=True,
    )[:25]:
        flagged_routes.append(
            {
                "route_id": prior.route_id,
                "route_short_name": prior.route_short_name,
                "route_label": format_route_label(prior.route_short_name, prior.route_type),
                "mode": prior.mode,
                "estimated_rush_mean_delay_s": prior.mean_delay_s,
                "estimated_rush_std_delay_s": prior.std_delay_s,
                "congestion_score": prior.congestion_score,
                "crowding_multiplier": prior.crowding_multiplier,
                "mode_tag": prior.mode_tag,
            }
        )

    return audits, flagged_routes
