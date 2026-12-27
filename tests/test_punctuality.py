"""Unit tests for Module 5: 100% Empirical Sofia Punctuality & Lateness Dashboard."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sofia_optimizer.etl import run_empirical_etl
from sofia_optimizer.exporter import export_punctuality_bundle
from sofia_optimizer.gtfs_utils import (
    find_static_gtfs_zip,
    format_gtfs_time,
    load_gtfs_into_duckdb,
    materialize_active_schedule,
    resolve_service_date,
)
from sofia_optimizer.punctuality import build_punctuality_dashboard


def test_punctuality_dashboard_returns_strict_empty_state_without_weekday_rt(
    mini_sofia_data_dir: Path,
    tmp_path: Path,
) -> None:
    """Weekend/holiday-only RT data must NEVER produce fake punctuality stats."""
    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, snap, resolved.service_date_iso, mini_sofia_data_dir)

        dash = build_punctuality_dashboard(con=con, etl=etl)
        assert dash.has_empirical_data is False
        assert dash.calibration_mode == "schedule_only"
        assert dash.total_observations == 0
        assert dash.overall is None
        assert dash.by_mode == []
        assert dash.by_hour == []
        assert dash.routes == []
        assert "2026-12-27" in dash.excluded_holiday_or_weekend_dates

        out_p = export_punctuality_bundle(dash, tmp_path, minify=True)
        parsed = json.loads(out_p.read_text(encoding="utf-8"))
        assert parsed["has_empirical_data"] is False
        assert parsed["routes"] == []
    finally:
        con.close()


def test_punctuality_dashboard_empirical_weekday_excludes_holidays_and_aggregates_accurately(
    tmp_path: Path,
) -> None:
    """Verify real multi-hour weekday RT produces exact punctuality buckets, curves, buildup, and excludes Dec 27."""
    data_dir = tmp_path / "collector_data"
    static_dir = data_dir / "static" / "2027-01-05"
    static_dir.mkdir(parents=True)
    zip_path = static_dir / "gtfs.zip"

    stops_csv = "\n".join(
        [
            "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,parent_station,stop_timezone,level_id",
            "S1,0001,ОРЛОВ МОСТ,,42.6905,23.3375,0,,,",
            "S2,0002,ХОТЕЛ ПЛИСКА,,42.6775,23.3620,0,,,",
            "S3,0003,УМБАЛ СВ. АННА,,42.6625,23.3790,0,,,",
        ]
    )
    routes_csv = "\n".join(
        [
            "route_id,agency_id,route_short_name,route_long_name,route_desc,route_type,route_url,route_color,route_text_color",
            "A204,A,204,Орлов мост - Дружба,,3,,BE1E2D,FFFFFF",
            "TM7,A,7,Център - Борово,,0,,E67E22,FFFFFF",
        ]
    )
    calendar_dates_csv = "service_id,date,exception_type\nWD,20270105,1\n"
    transfers_csv = "from_stop_id,to_stop_id,from_route_id,to_route_id,from_trip_id,to_trip_id,transfer_type,min_transfer_time\n"

    trips_rows = ["trip_id,route_id,service_id,trip_headsign,trip_short_name,direction_id,block_id,shape_id"]
    st_rows = ["trip_id,arrival_time,departure_time,stop_id,stop_sequence,stop_headsign,pickup_type,drop_off_type,timepoint"]

    # Create 60 weekday rush trips (30 Bus 204, 30 Tram 7) across 07:30..09:10 so span > 45m and rush_trips >= 50
    base_date_utc = datetime(2027, 1, 5, 0, 0, 0, tzinfo=timezone.utc) - timedelta(hours=2)  # Europe/Sofia = UTC+2 in Jan
    tu_records: list[dict] = []
    vp_records: list[dict] = []

    for i in range(30):
        dep0 = 7 * 3600 + 30 * 60 + i * 180  # every 3 min from 07:30 to 08:57 (87 min span!)
        # Bus 204: progressively builds delay across S1 (+60s), S2 (+240s = +4m late), S3 (+420s = +7m very late)
        tid_b = f"B204_{i}"
        trips_rows.append(f"{tid_b},A204,WD,Дружба,,0,BB_{i % 6},SH_B")
        for seq, (sid, sched_off, delay_s) in enumerate(
            [("S1", 0, 60), ("S2", 300, 240), ("S3", 600, 420)], start=1
        ):
            st_sec = dep0 + sched_off
            tstr = format_gtfs_time(st_sec)
            st_rows.append(f"{tid_b},{tstr},{tstr},{sid},{seq},,,,0")
            actual_ts = base_date_utc + timedelta(seconds=st_sec + delay_s)
            tu_records.append(
                {
                    "fetch_ts_utc": actual_ts,
                    "service_date": "2027-01-05",
                    "trip_id": tid_b,
                    "route_id": "A204",
                    "stop_id": sid,
                    "arrival_time_utc": actual_ts,
                    "departure_time_utc": actual_ts,
                    "is_deleted": False,
                }
            )
        # Packed & slow Bus 204 vehicle position
        vp_ts = base_date_utc + timedelta(seconds=dep0 + 120)
        vp_records.append(
            {
                "fetch_ts_utc": vp_ts,
                "vehicle_ts_utc": vp_ts,
                "service_date": "2027-01-05",
                "vehicle_id": f"V_B_{i % 6}",
                "trip_id": tid_b,
                "route_id": "A204",
                "stop_id": "S1",
                "current_status_id": 2,
                "current_status": "IN_TRANSIT_TO",
                "speed": 14.0,
                "occupancy_status_id": 3,  # STANDING_ROOM_ONLY
                "occupancy_status": "STANDING_ROOM_ONLY",
                "congestion_level_id": 3,
                "congestion_level": "CONGESTION",
                "is_deleted": False,
            }
        )

        # Tram 7: consistently on-time (+30s at all 3 stops) and comfortable
        tid_t = f"T7_{i}"
        trips_rows.append(f"{tid_t},TM7,WD,Борово,,0,BT_{i % 6},SH_T")
        for seq, (sid, sched_off, delay_s) in enumerate(
            [("S1", 0, 30), ("S2", 300, 30), ("S3", 600, 30)], start=1
        ):
            st_sec = dep0 + sched_off
            tstr = format_gtfs_time(st_sec)
            st_rows.append(f"{tid_t},{tstr},{tstr},{sid},{seq},,,,0")
            actual_ts = base_date_utc + timedelta(seconds=st_sec + delay_s)
            tu_records.append(
                {
                    "fetch_ts_utc": actual_ts,
                    "service_date": "2027-01-05",
                    "trip_id": tid_t,
                    "route_id": "TM7",
                    "stop_id": sid,
                    "arrival_time_utc": actual_ts,
                    "departure_time_utc": actual_ts,
                    "is_deleted": False,
                }
            )
        vp_records.append(
            {
                "fetch_ts_utc": vp_ts,
                "vehicle_ts_utc": vp_ts,
                "service_date": "2027-01-05",
                "vehicle_id": f"V_T_{i % 6}",
                "trip_id": tid_t,
                "route_id": "TM7",
                "stop_id": "S1",
                "current_status_id": 2,
                "current_status": "IN_TRANSIT_TO",
                "speed": 22.0,
                "occupancy_status_id": 1,  # MANY_SEATS_AVAILABLE
                "occupancy_status": "MANY_SEATS_AVAILABLE",
                "congestion_level_id": 1,
                "congestion_level": "RUNNING_SMOOTHLY",
                "is_deleted": False,
            }
        )

    # Also plant a Dec 27 holiday capture in its own Hive partition with wild +1500s delay!
    hol_ts = datetime(2026, 12, 27, 8, 0, 0, tzinfo=timezone.utc)
    hol_tu_records = [
        {
            "fetch_ts_utc": hol_ts,
            "service_date": "2026-12-27",
            "trip_id": "T7_0",
            "route_id": "TM7",
            "stop_id": "S1",
            "arrival_time_utc": hol_ts + timedelta(seconds=1500),
            "departure_time_utc": hol_ts + timedelta(seconds=1500),
            "is_deleted": False,
        }
    ]

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("stops.txt", stops_csv)
        zf.writestr("routes.txt", routes_csv)
        zf.writestr("transfers.txt", transfers_csv)
        zf.writestr("calendar_dates.txt", calendar_dates_csv)
        zf.writestr("trips.txt", "\n".join(trips_rows))
        zf.writestr("stop_times.txt", "\n".join(st_rows))

    vp_dir = data_dir / "realtime" / "vehicle_positions" / "service_date=2027-01-05" / "hour=08"
    tu_dir = data_dir / "realtime" / "trip_updates" / "service_date=2027-01-05" / "hour=08"
    hol_tu_dir = data_dir / "realtime" / "trip_updates" / "service_date=2026-12-27" / "hour=10"
    vp_dir.mkdir(parents=True)
    tu_dir.mkdir(parents=True)
    hol_tu_dir.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(vp_records), vp_dir / "vp.parquet")
    pq.write_table(pa.Table.from_pylist(tu_records), tu_dir / "tu.parquet")
    pq.write_table(pa.Table.from_pylist(hol_tu_records), hol_tu_dir / "tu_hol.parquet")

    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="2027-01-05", snapshot_date="2027-01-05")
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, "2027-01-05", resolved.service_date_iso, data_dir)

        assert etl.calibration_mode == "empirical_rt"

        dash = build_punctuality_dashboard(con=con, etl=etl)
        assert dash.has_empirical_data is True
        assert dash.included_service_dates == ["2027-01-05"]
        assert dash.excluded_holiday_or_weekend_dates == ["2026-12-27"]
        assert dash.total_observations == 180  # 60 trips * 3 stops (Dec 27 strictly excluded!)
        assert dash.distinct_trips == 60
        assert dash.overall is not None
        # Across 180 obs: 90 Tram7 (+30s on-time) + 30 Bus204 S1 (+60s on-time) = 120 on-time (66.7%),
        # 30 Bus204 S2 (+240s slightly late = 16.7%), 30 Bus204 S3 (+420s very late = 16.7%)!
        assert dash.overall.on_time_pct == pytest.approx(66.7, abs=0.2)
        assert dash.overall.late_over_3m_pct == pytest.approx(33.3, abs=0.2)
        assert dash.overall.late_over_5m_pct == pytest.approx(16.7, abs=0.2)

        assert len(dash.by_mode) == 2
        assert len(dash.by_hour) >= 2
        assert len(dash.by_weekday) == 1
        assert dash.by_weekday[0].weekday_en == "Tuesday"

        # Leaderboard: Bus 204 must rank #1 worst (66.7% > 3m late, standing 100%, growing stop buildup)
        assert len(dash.routes) == 2
        bus204 = dash.routes[0]
        assert bus204.route_id == "A204"
        assert bus204.late_over_3m_pct == pytest.approx(66.7, abs=0.2)
        assert bus204.standing_or_full_pct == pytest.approx(100.0, abs=0.1)
        assert bus204.mean_speed_kmh == pytest.approx(14.0, abs=0.1)
        assert bus204.pain_index is not None and bus204.pain_index > 60.0
        # Stop-by-stop buildup: S1 (60s) -> S2 (240s) -> S3 (420s)
        assert [s.mean_delay_s for s in bus204.stop_buildup] == [60.0, 240.0, 420.0]

        # Tram 7 must be 100% on-time (proving Dec 27's +1500s outlier was strictly excluded!)
        tram7 = dash.routes[1]
        assert tram7.route_id == "TM7"
        assert tram7.on_time_pct == pytest.approx(100.0, abs=0.1)
        assert tram7.mean_delay_s == pytest.approx(30.0, abs=0.1)
    finally:
        con.close()
