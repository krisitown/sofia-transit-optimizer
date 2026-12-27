"""Unit tests for Module 3 AM/PM Regime Zero-New-Bus Optimizer and Module 4 Exporters."""

from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

import duckdb
import pytest

from sofia_optimizer.audit import run_full_audit
from sofia_optimizer.etl import run_empirical_etl
from sofia_optimizer.exporter import (
    export_audit_report,
    export_gtfs_patch,
    export_showcase_bundle,
)
from sofia_optimizer.gtfs_utils import (
    find_static_gtfs_zip,
    format_gtfs_time,
    load_gtfs_into_duckdb,
    materialize_active_schedule,
    resolve_service_date,
)
from sofia_optimizer.optimizer import (
    SHIFT_STEP_SEC,
    TripSpan,
    classify_trip_regimes,
    compute_regime_bounds_and_headways,
    optimize_timetable,
    verify_zero_new_bus_invariants,
)


def test_optimizer_strictly_improves_out_of_sample_and_preserves_zero_new_buses(
    mini_sofia_data_dir: Path,
    tmp_path: Path,
) -> None:
    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, snap, resolved.service_date_iso, mini_sofia_data_dir)
        audit = run_full_audit(con, etl, resolved.service_date_iso, resolved.note, audit_scenarios=100)

        opt = optimize_timetable(
            con=con,
            etl=etl,
            audit=audit,
            n_scenarios=150,
            val_scenarios=150,
            train_seed=11,
            val_seed=99,
            cpsat_time_limit_s=3.0,
        )

        # 1) Strict Zero-New-Bus, 1-minute AM/PM Regime, & Zero-Dummy-Data invariants
        assert opt.calibration_mode == "schedule_only"
        assert opt.train_scenarios == 0 and opt.val_scenarios == 0
        assert opt.runtime_recalibration == []
        proof = opt.fleet_neutral_proof
        assert proof.verified is True
        assert proof.regime_mode == "am_pm_independent_midday_untouched"
        assert proof.shift_granularity_s == 60
        assert proof.extra_vehicles_required == 0
        assert proof.optimized_peak_concurrent_vehicles <= proof.baseline_peak_concurrent_vehicles
        assert proof.trip_count_delta == 0
        assert proof.block_count_delta == 0
        assert proof.block_turnaround_violations == 0
        assert proof.headway_preservation_max_error_s == 0.0
        assert proof.tram_gauge_violations == 0
        assert proof.metro_max_abs_shift_s == 0
        assert "M2" in proof.metro_routes_locked
        assert proof.routes_shifted_am_count >= 1
        assert proof.routes_shifted_pm_count >= 1

        # Every route shift is a whole minute (multiple of 60s) & Midday is strictly 0s!
        for d in opt.route_shifts:
            assert d.shift_am_s % SHIFT_STEP_SEC == 0
            assert d.shift_pm_s % SHIFT_STEP_SEC == 0
            assert d.shift_midday_s == 0
            assert d.am_bounds_s[0] <= d.shift_am_s <= d.am_bounds_s[1]
            assert d.pm_bounds_s[0] <= d.shift_pm_s <= d.pm_bounds_s[1]
            if d.route_type == 1:
                assert d.shift_am_s == 0 and d.shift_pm_s == 0
            else:
                assert d.midday_trips_untouched > 0
                assert "am" in d.sample_timetable and "midday" in d.sample_timetable and "pm" in d.sample_timetable
                assert len(d.sample_timetable["midday"]) >= 1
                assert all(r["shift_min"] == 0 and r["old"] == r["new"] for r in d.sample_timetable["midday"])

        # 2) Stage 1 CP-SAT warm-start + Stage 2 Monte Carlo strictly improve held-out val objective!
        base = opt.stages["baseline"]
        cpsat = opt.stages["cpsat_warmstart"]
        stoch = opt.stages["stochastic_optimized"]

        assert cpsat.val_objective < base.val_objective
        assert stoch.val_objective < base.val_objective
        assert stoch.train_objective <= cpsat.train_objective + 1e-6

        # Out-of-sample transfer wait, 10-min tail miss rate, AND bunched corridor EWT all drop sharply!
        assert stoch.val_weighted_mean_wait_s < base.val_weighted_mean_wait_s - 30.0
        assert stoch.val_weighted_tail_miss_10m_rate < base.val_weighted_tail_miss_10m_rate * 0.70
        assert stoch.val_sched_corridor_ewt_s < base.val_sched_corridor_ewt_s - 80.0
        assert stoch.val_weighted_corridor_ewt_s < base.val_weighted_corridor_ewt_s * 0.35

        # 3) Rich Old vs. New Timetable fields on every transfer card
        for tr in opt.transfer_results:
            assert tr.from_shift_s % 60 == 0 and tr.to_shift_s % 60 == 0
            assert tr.from_shift_s == (tr.from_shift_am_s if tr.window == "AM_RUSH" else tr.from_shift_pm_s)
            assert tr.to_shift_s == (tr.to_shift_am_s if tr.window == "AM_RUSH" else tr.to_shift_pm_s)
            assert 1 <= len(tr.timetable_rows) <= 6
            for row in tr.timetable_rows:
                assert set(row.keys()) == {
                    "old_dep_hhmm",
                    "new_dep_hhmm",
                    "shift_min",
                    "conn_hhmm",
                    "wait_before_s",
                    "wait_after_s",
                }
            assert len(tr.midday_sample_hhmm) >= 1
            assert "min_before_s" in tr.transition_layover_proof
            assert "min_after_s" in tr.transition_layover_proof
            assert "regime_transition_note" in tr.transition_layover_proof

        # 4) Exporters produce valid JSON bundle, audit report, clean regime CSV, and GTFS stop_times preview
        out_dir = tmp_path / "exports"
        audit_p = export_audit_report(etl, audit, out_dir)
        bundle_p = export_showcase_bundle(etl, audit, opt, out_dir)
        patch = export_gtfs_patch(con, opt, out_dir)

        bundle = json.loads(bundle_p.read_text(encoding="utf-8"))
        assert bundle["fleet_neutral_proof"]["verified"] is True
        assert bundle["fleet_neutral_proof"]["extra_vehicles_required"] == 0
        assert bundle["fleet_neutral_proof"]["regime_mode"] == "am_pm_independent_midday_untouched"
        assert bundle["fleet_neutral_proof"]["shift_granularity_s"] == 60
        assert len(bundle["hubs"]) >= 1
        assert len(bundle["transfers"]) >= 4
        assert len(bundle["corridors"]) >= 1
        assert len(bundle["top_10_quick_wins"]) >= 1
        # Quick wins actions reflect whole-minute AM/PM regime tags
        for w in bundle["top_10_quick_wins"]:
            assert "(AM)" in w["action"] or "(PM)" in w["action"] or "aligned" in w["action"].lower()
        assert audit_p.is_file()

        expected_csv_cols = [
            "route_id",
            "route_label",
            "mode",
            "shift_am_min",
            "shift_midday_min",
            "shift_pm_min",
            "am_trips_shifted",
            "pm_trips_shifted",
            "midday_trips_untouched",
            "min_transition_layover_before_min",
            "min_transition_layover_after_min",
            "blocks_count",
        ]
        with open(patch["stop_times_shifts_csv"], "r", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            assert reader.fieldnames == expected_csv_cols
            shift_rows = list(reader)
        assert len(shift_rows) >= 3
        assert all(int(r["shift_midday_min"]) == 0 for r in shift_rows)

        # Verify stop_times_preview.txt NEVER shifts OFF_PEAK / Midday trips!
        trip_regimes, _ = classify_trip_regimes(con)
        with open(patch["stop_times_preview_txt"], "r", encoding="utf-8") as fh:
            st_rows = list(csv.DictReader(fh))
        assert len(st_rows) > 0
        assert "trip_id" in st_rows[0] and "arrival_time" in st_rows[0]
        assert all(trip_regimes[r["trip_id"]] in ("AM_RUSH", "PM_RUSH") for r in st_rows)
    finally:
        con.close()


def test_asymmetric_per_block_layover_bounds_and_violation_detection(
    mini_sofia_data_dir: Path,
) -> None:
    """Verify exact asymmetric block_id transition layover bounds and violation catching."""
    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, snap, resolved.service_date_iso, mini_sofia_data_dir)
        audit = run_full_audit(con, etl, resolved.service_date_iso, resolved.note, audit_scenarios=60)

        # Construct controlled synthetic route with asymmetric block gaps:
        #   OFF_PEAK (06:00-06:30) --[gap=480s = 8m -> slack=120s = 2m]--> AM_RUSH (06:38-07:45)
        #   AM_RUSH  (08:30-09:10) --[gap=780s = 13m -> slack=420s = 7m]--> OFF_PEAK (09:23-09:50)
        #   OFF_PEAK (15:30-16:00) --[gap=240s = 4m < 6m -> slack=0s]---> PM_RUSH (16:04-17:30)
        #   PM_RUSH  (18:30-19:00) --[gap=660s = 11m -> slack=300s = 5m]--> OFF_PEAK (19:11-19:40)
        # Headway = 1200s (20 min) -> H/2 = 600s (10 min) so block layovers are the active binding limits!
        spans = [
            TripSpan("R_SYN", "99", 3, "T_E", "BLK1", 0, 6 * 3600, 6 * 3600 + 1800),
            TripSpan("R_SYN", "99", 3, "T_AM1", "BLK1", 0, 6 * 3600 + 2280, 7 * 3600 + 2700),
            TripSpan("R_SYN", "99", 3, "T_AM2", "BLK1", 0, 8 * 3600 + 1800, 9 * 3600 + 600),
            TripSpan("R_SYN", "99", 3, "T_MID", "BLK1", 0, 9 * 3600 + 1380, 9 * 3600 + 3000),
            TripSpan("R_SYN", "99", 3, "T_PRE_PM", "BLK1", 0, 15 * 3600 + 1800, 16 * 3600),
            TripSpan("R_SYN", "99", 3, "T_PM1", "BLK1", 0, 16 * 3600 + 240, 17 * 3600 + 1800),
            TripSpan("R_SYN", "99", 3, "T_PM2", "BLK1", 0, 18 * 3600 + 1800, 19 * 3600),
            TripSpan("R_SYN", "99", 3, "T_LATE", "BLK1", 0, 19 * 3600 + 660, 19 * 3600 + 2400),
        ]
        custom_regimes = {
            "T_E": "OFF_PEAK",
            "T_AM1": "AM_RUSH",
            "T_AM2": "AM_RUSH",
            "T_MID": "OFF_PEAK",
            "T_PRE_PM": "OFF_PEAK",
            "T_PM1": "PM_RUSH",
            "T_PM2": "PM_RUSH",
            "T_LATE": "OFF_PEAK",
        }
        custom_by_route = {"R_SYN": spans}

        _hws, _rtypes, bounds = compute_regime_bounds_and_headways(
            con=con,
            route_ids=["R_SYN"],
            audit=audit,
            trip_regimes=custom_regimes,
            trips_by_route=custom_by_route,
        )
        # Expected exact asymmetric bounds in 60s steps:
        # AM: lo = -2 (-120s from 8m gap), hi = +7 (+420s from 13m gap)
        # PM: lo = 0  (0s from 4m < 6m gap!), hi = +5 (+300s from 11m gap)
        assert bounds[("R_SYN", "AM_RUSH")] == (-2, 7)
        assert bounds[("R_SYN", "PM_RUSH")] == (0, 5)

        # Feasible extreme shifts: AM = -120s, PM = +300s -> 0 violations!
        ok_proof, _decs, _lay = verify_zero_new_bus_invariants(
            con=con,
            shifts_sec={("R_SYN", "AM_RUSH"): -120, ("R_SYN", "PM_RUSH"): 300},
            route_headways={"R_SYN": 1200.0},
            bounds_steps=bounds,
            trip_regimes=custom_regimes,
            trips_by_route=custom_by_route,
        )
        assert ok_proof.verified is True
        assert ok_proof.block_turnaround_violations == 0
        assert ok_proof.min_transition_layover_before_s == 240  # Pre-PM gap started at 4m
        assert ok_proof.min_transition_layover_after_s == 360   # +5m PM shift raised 4m->9m; 8m/11m gaps sit right at 6m floor!

        # Infeasible shift squeezing 8m AM gap down to 5m (< 6m floor) -> MUST flag violation!
        bad_am_proof, _, _ = verify_zero_new_bus_invariants(
            con=con,
            shifts_sec={("R_SYN", "AM_RUSH"): -180, ("R_SYN", "PM_RUSH"): 0},
            route_headways={"R_SYN": 1200.0},
            bounds_steps=bounds,
            trip_regimes=custom_regimes,
            trips_by_route=custom_by_route,
        )
        assert bad_am_proof.block_turnaround_violations == 1
        assert bad_am_proof.verified is False

        # Infeasible shift squeezing already-short 4m PM gap down to 3m -> MUST flag violation!
        bad_pm_proof, _, _ = verify_zero_new_bus_invariants(
            con=con,
            shifts_sec={("R_SYN", "AM_RUSH"): 0, ("R_SYN", "PM_RUSH"): -60},
            route_headways={"R_SYN": 1200.0},
            bounds_steps=bounds,
            trip_regimes=custom_regimes,
            trips_by_route=custom_by_route,
        )
        assert bad_pm_proof.block_turnaround_violations == 1
        assert bad_pm_proof.verified is False
    finally:
        con.close()


def test_independent_am_pm_shifts_solve_opposite_rush_misalignments(tmp_path: Path) -> None:
    """Prove AM and PM regimes choose independent optimal shifts when AM & PM misalign differently."""
    zip_path = tmp_path / "am_pm_asym.zip"
    stops_csv = "\n".join(
        [
            "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,parent_station,stop_timezone,level_id",
            "M100,M100,МЕТРО ЦЕНТЪР,,42.6977,23.3219,0,M100St,,",
            "M101,M101,МЕТРО ЮГ,,42.6700,23.3219,0,M101St,,",
            "B100,0100,ЦЕНТЪР,,42.6979,23.3221,0,,,",
            "B101,0101,ЮГ,,42.6800,23.3221,0,,,",
        ]
    )
    routes_csv = "\n".join(
        [
            "route_id,agency_id,route_short_name,route_long_name,route_desc,route_type,route_url,route_color,route_text_color",
            "M1,A,M1,Център - Юг,,1,,0055AA,FFFFFF",
            "A50,A,50,Център - Юг,,3,,BE1E2D,FFFFFF",
        ]
    )
    transfers_csv = "\n".join(
        [
            "from_stop_id,to_stop_id,from_route_id,to_route_id,from_trip_id,to_trip_id,transfer_type,min_transfer_time",
            "M100,B100,,,,,2,90",
        ]
    )
    calendar_dates_csv = "service_id,date,exception_type\nWD,20270104,1\n"

    trips_rows = ["trip_id,route_id,service_id,trip_headsign,trip_short_name,direction_id,block_id,shape_id"]
    st_rows = ["trip_id,arrival_time,departure_time,stop_id,stop_sequence,stop_headsign,pickup_type,drop_off_type,timepoint"]

    def add_trip(tid: str, rid: str, blk: str, shape: str, pts: list[tuple[str, int]]) -> None:
        trips_rows.append(f"{tid},{rid},WD,ЮГ,,0,{blk},{shape}")
        for seq, (sid, ts) in enumerate(pts, start=1):
            tstr = format_gtfs_time(ts)
            st_rows.append(f"{tid},{tstr},{tstr},{sid},{seq},,,,0")

    # Metro M1 every 12 min all day (07:00..20:30) at :00, :12, :24, :36, :48
    for idx, t0 in enumerate(range(7 * 3600, 20 * 3600 + 1800, 720)):
        add_trip(f"M1_{idx}", "M1", f"BM1_{idx % 4}", "M1_0", [("M100", t0), ("M101", t0 + 300)])

    # Bus 50 every 12 min with OPPOSITE misalignments in AM vs PM, plenty of 27-min block layover:
    # - AM (07:00..10:00): Bus 50 departs at M1 + 0s (walk=90s -> misses M1 by 90s! Needs +2 min!)
    # - Midday (10:36..15:36): Bus 50 departs at M1 + 300s (must stay strictly untouched!)
    # - PM (16:36..20:24): Bus 50 departs at M1 + 360s (waits 4.5 min after M1! Uniquely needs -4 min!)
    for idx, t0 in enumerate(range(7 * 3600, 20 * 3600 + 1800, 720)):
        if t0 < 10 * 3600:
            offset = 0      # AM: leaves 90s too early -> uniquely optimal shift = +120s (> 0)
        elif t0 < 16 * 3600:
            offset = 300    # Midday: untouched
        else:
            offset = 360    # PM: leaves 4.5m after walk -> uniquely optimal shift = -240s (< 0)
        dep = t0 + offset
        add_trip(f"A50_{idx}", "A50", f"BA50_{idx % 4}", "A50_0", [("B100", dep), ("B101", dep + 420)])

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("stops.txt", stops_csv)
        zf.writestr("routes.txt", routes_csv)
        zf.writestr("transfers.txt", transfers_csv)
        zf.writestr("calendar_dates.txt", calendar_dates_csv)
        zf.writestr("trips.txt", "\n".join(trips_rows))
        zf.writestr("stop_times.txt", "\n".join(st_rows))

    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday")
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, None, resolved.service_date_iso, None)
        audit = run_full_audit(con, etl, resolved.service_date_iso, resolved.note, audit_scenarios=80)
        opt = optimize_timetable(
            con=con,
            etl=etl,
            audit=audit,
            n_scenarios=120,
            val_scenarios=120,
            train_seed=7,
            val_seed=77,
            cpsat_time_limit_s=3.0,
        )

        a50 = next(d for d in opt.route_shifts if d.route_id == "A50")
        # Independent AM vs PM regimes MUST shift in opposite directions!
        assert a50.shift_am_s > 0
        assert a50.shift_pm_s < 0
        assert a50.shift_am_s != a50.shift_pm_s
        assert a50.shift_midday_s == 0
        assert a50.shift_am_s % 60 == 0 and a50.shift_pm_s % 60 == 0
        assert opt.fleet_neutral_proof.verified is True
        assert opt.stages["stochastic_optimized"].val_weighted_mean_wait_s < opt.stages["baseline"].val_weighted_mean_wait_s - 80.0
        assert opt.stages["stochastic_optimized"].val_weighted_tail_miss_10m_rate < 0.02
        assert opt.stages["stochastic_optimized"].val_weighted_near_miss_rate < 0.02
    finally:
        con.close()


def test_granularity_violation_and_global_peak_clamping(mini_sofia_data_dir: Path) -> None:
    """Verify non-60s shifts fail verification and _enforce_zero_extra_vehicles clamps peak spikes."""
    from sofia_optimizer.optimizer import _StochasticEvaluator, _enforce_zero_extra_vehicles

    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, snap, resolved.service_date_iso, mini_sofia_data_dir)
        audit = run_full_audit(con, etl, resolved.service_date_iso, resolved.note, audit_scenarios=60)
        trip_regimes, trips_by_route = classify_trip_regimes(con)
        rids = sorted(trips_by_route.keys())
        hws, _rtypes, bounds = compute_regime_bounds_and_headways(con, rids, audit, trip_regimes, trips_by_route)

        # 1) Non-60s shift (e.g. 30s) MUST fail granularity check
        bad_gran_shifts = {vk: 0 for vk in bounds}
        bad_gran_shifts[("TB9", "AM_RUSH")] = 30
        bad_proof, _, _ = verify_zero_new_bus_invariants(
            con=con,
            shifts_sec=bad_gran_shifts,
            route_headways=hws,
            bounds_steps=bounds,
            trip_regimes=trip_regimes,
            trips_by_route=trips_by_route,
        )
        assert bad_proof.verified is False

        # 2) Deliberately over-peak shift dict (TB9 -360s, TM7 -240s) gets strictly clamped to 0 extra vehicles
        over_peak_shifts = {vk: 0 for vk in bounds}
        over_peak_shifts[("TB9", "AM_RUSH")] = -360
        over_peak_shifts[("TB9", "PM_RUSH")] = -240
        over_peak_shifts[("TM7", "AM_RUSH")] = 180
        over_peak_shifts[("TM7", "PM_RUSH")] = -240

        empty_eval = _StochasticEvaluator(transfers=[], corridors=[], bounds_steps=bounds)
        clamped = _enforce_zero_extra_vehicles(over_peak_shifts, trips_by_route, trip_regimes, empty_eval)
        clamped_proof, _, _ = verify_zero_new_bus_invariants(
            con=con,
            shifts_sec=clamped,
            route_headways=hws,
            bounds_steps=bounds,
            trip_regimes=trip_regimes,
            trips_by_route=trips_by_route,
        )
        assert clamped_proof.verified is True
        assert clamped_proof.extra_vehicles_required == 0
        assert clamped_proof.optimized_peak_concurrent_vehicles <= clamped_proof.baseline_peak_concurrent_vehicles
    finally:
        con.close()

