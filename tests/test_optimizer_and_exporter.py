"""Unit tests for Module 3 Zero-New-Bus Optimizer and Module 4 Exporters."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import duckdb

from sofia_optimizer.audit import run_full_audit
from sofia_optimizer.etl import run_empirical_etl
from sofia_optimizer.exporter import (
    export_audit_report,
    export_gtfs_patch,
    export_showcase_bundle,
)
from sofia_optimizer.gtfs_utils import (
    find_static_gtfs_zip,
    load_gtfs_into_duckdb,
    materialize_active_schedule,
    resolve_service_date,
)
from sofia_optimizer.optimizer import optimize_timetable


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

        # 1) Strict Zero-New-Bus invariants
        proof = opt.fleet_neutral_proof
        assert proof.verified is True
        assert proof.extra_vehicles_required == 0
        assert proof.trip_count_delta == 0
        assert proof.block_count_delta == 0
        assert proof.block_turnaround_violations == 0
        assert proof.headway_preservation_max_error_s == 0.0
        assert proof.tram_gauge_violations == 0
        assert proof.metro_max_abs_shift_s == 0
        assert "M2" in proof.metro_routes_locked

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

        # 3) Exporters produce valid JSON bundle, audit report, CSV shifts, and GTFS stop_times preview
        out_dir = tmp_path / "exports"
        audit_p = export_audit_report(etl, audit, out_dir)
        bundle_p = export_showcase_bundle(etl, audit, opt, out_dir)
        patch = export_gtfs_patch(con, opt, out_dir)

        bundle = json.loads(bundle_p.read_text(encoding="utf-8"))
        assert bundle["fleet_neutral_proof"]["verified"] is True
        assert bundle["fleet_neutral_proof"]["extra_vehicles_required"] == 0
        assert len(bundle["hubs"]) >= 1
        assert len(bundle["transfers"]) >= 4
        assert len(bundle["corridors"]) >= 1
        assert len(bundle["top_10_quick_wins"]) >= 1
        assert audit_p.is_file()

        with open(patch["stop_times_shifts_csv"], "r", encoding="utf-8") as fh:
            shift_rows = list(csv.DictReader(fh))
        assert len(shift_rows) >= 3
        assert all(r["fleet_neutral"] == "TRUE" for r in shift_rows)

        with open(patch["stop_times_preview_txt"], "r", encoding="utf-8") as fh:
            st_rows = list(csv.DictReader(fh))
        assert len(st_rows) > 0
        assert "trip_id" in st_rows[0] and "arrival_time" in st_rows[0]
    finally:
        con.close()
