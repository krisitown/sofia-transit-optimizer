"""Unit tests for transfer wait math, near-miss rates, corridor EWT, and Module 2 audit."""

from __future__ import annotations

from pathlib import Path

import duckdb
import numpy as np
import pytest

from sofia_optimizer.audit import run_full_audit
from sofia_optimizer.etl import run_empirical_etl
from sofia_optimizer.gtfs_utils import (
    find_static_gtfs_zip,
    load_gtfs_into_duckdb,
    materialize_active_schedule,
    resolve_service_date,
)
from sofia_optimizer.metrics import (
    classify_transfer_root_cause,
    compute_corridor_ewt_1d,
    compute_scheduled_transfer_metrics,
    compute_stochastic_transfer_metrics,
)


def test_transfer_wait_and_near_miss_math() -> None:
    # Incoming arrives at 0, 600, 1200; walk = 90s -> ready at 90, 690, 1290
    inc = np.array([0.0, 600.0, 1200.0])
    # Outgoing departs at 60, 660, 1260, 1860 -> passenger misses EVERY bus by 30s (< 180s near-miss!)
    # and waits 570s (9.5 min) for the next bus!
    out = np.array([60.0, 660.0, 1260.0, 1860.0])

    mean_w, tail_10m, nm_rate = compute_scheduled_transfer_metrics(inc, out, walk_s=90.0)
    assert mean_w == pytest.approx(570.0)
    assert tail_10m == pytest.approx(0.0)
    assert nm_rate == pytest.approx(1.0)

    # Shift outgoing by +60s -> departures at 120, 720, 1320 -> passenger waits 30s, 0% near-miss!
    mean_w2, tail_10m2, nm_rate2 = compute_scheduled_transfer_metrics(inc, out + 60.0, walk_s=90.0)
    assert mean_w2 == pytest.approx(30.0)
    assert tail_10m2 == pytest.approx(0.0)
    assert nm_rate2 == pytest.approx(0.0)


def test_stochastic_transfer_captures_delay_buffer() -> None:
    inc = np.array([0.0, 720.0, 1440.0], dtype=np.float32)
    out = np.array([100.0, 820.0, 1540.0, 2260.0], dtype=np.float32)
    # Incoming delayed +60s in all scenarios -> ready = 0 + 90 + 60 = 150 -> misses 100s departure!
    in_del = np.full((3, 50), 60.0, dtype=np.float32)
    out_del = np.zeros((4, 50), dtype=np.float32)

    base = compute_stochastic_transfer_metrics(inc, out, walk_s=90.0, in_delays=in_del, out_delays=out_del)
    # Scheduled wait is tiny (10s), but stochastic wait jumps to 670s (>=10m tail!)
    assert base.scheduled_mean_wait_s == pytest.approx(10.0)
    assert base.stochastic_mean_wait_s == pytest.approx(670.0)
    assert base.tail_miss_10m_rate == pytest.approx(1.0)
    assert base.near_miss_rate == pytest.approx(1.0)

    # Shifting outgoing by +90s gives a safe 40s buffer after delay -> wait drops from 670s to 40s!
    shifted = compute_stochastic_transfer_metrics(
        inc, out, walk_s=90.0, in_delays=in_del, out_delays=out_del, shift_out_s=90.0
    )
    assert shifted.stochastic_mean_wait_s == pytest.approx(40.0)
    assert shifted.tail_miss_10m_rate == pytest.approx(0.0)
    assert shifted.near_miss_rate == pytest.approx(0.0)


def test_corridor_ewt_uniform_vs_clumped() -> None:
    # Perfectly uniform 6-minute combined departures -> EWT == 0, clumping == 0
    uniform = np.arange(0.0, 3600.0, 360.0)
    u_stats = compute_corridor_ewt_1d(uniform)
    assert u_stats.mean_headway_s == pytest.approx(360.0)
    assert u_stats.ideal_wait_s == pytest.approx(180.0)
    assert u_stats.ewt_s == pytest.approx(0.0, abs=1e-6)
    assert u_stats.clumping_index == pytest.approx(0.0)

    # Severely bunched pair: two routes departing 30s apart every 12 minutes -> huge EWT & 50% clumping!
    r1 = np.arange(0.0, 3600.0, 720.0)
    r2 = r1 + 30.0
    bunched = np.concatenate([r1, r2])
    b_stats = compute_corridor_ewt_1d(bunched)
    assert b_stats.ewt_s > 130.0
    assert b_stats.clumping_index >= 0.45
    assert b_stats.max_gap_s == pytest.approx(690.0)


def test_root_cause_classification() -> None:
    assert classify_transfer_root_cause(360, 720, 20, 420, 0.7, 0.0) == "incoming_delay_drift"
    assert classify_transfer_root_cause(360, 720, 500, 510, 0.8, 0.8) == "schedule_misalignment"
    assert classify_transfer_root_cause(420, 600, 260, 290, 0.25, 0.1) == "headway_beat"
    assert classify_transfer_root_cause(360, 720, 150, 180, 0.05, 0.0) == "well_aligned"


def test_full_audit_discovers_hubs_and_multimodal_corridor(mini_sofia_data_dir: Path) -> None:
    zip_path, snap = find_static_gtfs_zip(data_dir=mini_sofia_data_dir)
    con = duckdb.connect(":memory:")
    try:
        load_gtfs_into_duckdb(con, zip_path)
        resolved = resolve_service_date(con, requested_date="auto-weekday", snapshot_date=snap)
        materialize_active_schedule(con, resolved.service_date_gtfs)
        etl = run_empirical_etl(con, zip_path, snap, resolved.service_date_iso, mini_sofia_data_dir)

        audit = run_full_audit(
            con=con,
            etl=etl,
            service_date_iso=resolved.service_date_iso,
            date_resolution_note=resolved.note,
            audit_scenarios=80,
        )
        # Must discover NDK Metro hub + Metro->Surface transfers
        assert any(h.is_metro_hub and "NDK" in h.name_en or "PALACE" in h.name_en for h in audit.hubs)
        assert len(audit.transfers) >= 4
        # Must discover shared Bus 72 + Trolley 9 corridor via shared physical stop_codes (0328..0403)!
        assert len(audit.corridors) >= 1
        corr = audit.corridors[0]
        assert set(corr.route_ids) == {"A72", "TB9"}
        assert corr.shared_stop_count == 4
        assert corr.scheduled_ewt_s > 100.0
    finally:
        con.close()
