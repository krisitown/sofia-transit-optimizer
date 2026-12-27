"""Unit tests for GTFS service-day resolution, string preservation, and Module 1 ETL."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from sofia_optimizer.etl import run_empirical_etl
from sofia_optimizer.gtfs_utils import (
    find_static_gtfs_zip,
    format_gtfs_time,
    load_gtfs_into_duckdb,
    materialize_active_schedule,
    parse_gtfs_time,
    resolve_service_date,
)


def test_gtfs_time_roundtrip_past_midnight() -> None:
    assert parse_gtfs_time("07:30:00") == 27000
    assert parse_gtfs_time("25:15:30") == 25 * 3600 + 15 * 60 + 30
    assert format_gtfs_time(25 * 3600 + 15 * 60 + 30) == "25:15:30"


def test_auto_weekday_resolution_and_leading_zeros(mini_sofia_data_dir: Path) -> None:
    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    assert snap == "2026-12-27"

    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)

        # Leading zero on stop_code '0328' MUST be preserved as string!
        code = con.execute("SELECT stop_code, stop_name_en FROM stops_enriched WHERE stop_id = 'A0328'").fetchall()[0]
        assert code == ("0328", "NDK")

        # auto-weekday must skip 2026-12-27 (Sun) and 2027-01-01 (reduced holiday) and pick 2027-01-04 (Mon)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        assert resolved.service_date_iso == "2027-01-04"
        assert resolved.service_date_gtfs == "20270104"
        assert resolved.active_trips > 100

        # Explicit holiday date lookup works
        hol = resolve_service_date(con, requested_date="2026-12-27", snapshot_date=snap)
        assert hol.service_date_iso == "2026-12-27"
        assert hol.active_trips == 12

        # Unknown date raises ValueError
        with pytest.raises(ValueError, match="not active"):
            resolve_service_date(con, requested_date="2028-05-01")

        # Derived direction_id works even though trips.direction_id is blank
        stats = materialize_active_schedule(con, resolved.service_date_gtfs)
        assert stats["active_routes"] == 4
        dirs = con.execute("SELECT DISTINCT direction_id FROM active_trips WHERE route_id = 'A72' ORDER BY 1").fetchall()
        assert [d[0] for d in dirs] == [0, 1]
    finally:
        con.close()


def test_empirical_etl_hybrid_arrivals_and_telemetry(mini_sofia_data_dir: Path) -> None:
    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        materialize_active_schedule(con, resolved.service_date_gtfs)

        etl = run_empirical_etl(
            con=con,
            gtfs_zip_path=zip_path,
            static_snapshot_date=snap,
            target_service_date=resolved.service_date_iso,
            data_dir=mini_sofia_data_dir,
        )

        # Short weekend capture -> must gracefully report dry_run_calibrated
        assert etl.calibration_mode == "dry_run_calibrated"
        assert etl.rt_telemetry.has_realtime_data is True
        assert etl.rt_telemetry.vp_rows == 2
        assert etl.rt_telemetry.occupancy_populated_pct == 100.0
        assert etl.rt_telemetry.congestion_populated_pct == 100.0

        # Outlier > 180 min (tu2 at A0402) MUST be excluded; GPS (A0328) + TU fallback (A0401) kept!
        assert etl.rt_telemetry.tu_valid_delay_rows == 1
        assert etl.rt_telemetry.hybrid_arrival_events_gps == 1
        assert etl.rt_telemetry.hybrid_arrival_events_tu_fallback == 1
        assert etl.rt_telemetry.hybrid_arrival_events_total == 2

        # Live crowding from A72 should elevate its crowding_multiplier above 1.0
        assert etl.route_delay_priors["A72"].crowding_multiplier > 1.15
        # Metro M2 must have zero mean delay prior
        assert etl.route_delay_priors["M2"].mean_delay_s == 0.0
    finally:
        con.close()
