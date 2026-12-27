"""Module 4: Showcase JSON Bundle & ЦГМ GTFS Patch Exporter."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from sofia_optimizer.gtfs_utils import format_gtfs_time
from sofia_optimizer.models import AuditResult, ETLResult, OptimizationResult


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def export_audit_report(
    etl: ETLResult,
    audit: AuditResult,
    out_dir: Path,
) -> Path:
    """Write complete Module 1 + Module 2 audit report to `out_dir/audit_report.json`."""
    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "service_date": audit.service_date,
        "date_resolution_note": audit.date_resolution_note,
        "calibration_mode": etl.calibration_mode,
        "summary_metrics": audit.summary_metrics,
        "rt_telemetry": etl.rt_telemetry.model_dump(exclude={"route_stats"}),
        "rt_route_stats_count": len(etl.rt_telemetry.route_stats),
        "flagged_drift_routes": etl.flagged_drift_routes,
        "segment_runtime_audits": [s.model_dump() for s in etl.segment_audits[:100]],
        "hubs": [h.model_dump() for h in audit.hubs],
        "transfers": [
            t.model_dump(exclude={"incoming_times_s", "outgoing_times_s"})
            for t in audit.transfers
        ],
        "corridors": [
            c.model_dump(exclude={"per_route_departures_s"})
            for c in audit.corridors
        ],
    }

    target = out_dir / "audit_report.json"
    _atomic_write_text(target, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return target


def export_showcase_bundle(
    etl: ETLResult,
    audit: AuditResult,
    opt: OptimizationResult,
    out_dir: Path,
) -> Path:
    """Write frontend-ready `outputs/showcase_bundle.json` for Map, Timeline, Widget & Top-10 Wins."""
    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Aggregate hub-level before/after metrics for the Sofia Transfer Pulse Map
    hub_transfers: dict[str, list[Any]] = defaultdict(list)
    for tr in opt.transfer_results:
        hub_transfers[tr.hub_id].append(tr)

    hubs_before_after: list[dict[str, Any]] = []
    for h in audit.hubs:
        trs = hub_transfers.get(h.hub_id, [])
        if not trs:
            continue
        w_sum = sum(t.importance_weight for t in trs) or 1.0
        b_wait = sum(t.importance_weight * t.baseline_mean_wait_s for t in trs) / w_sum
        o_wait = sum(t.importance_weight * t.optimized_mean_wait_s for t in trs) / w_sum
        b_p90 = sum(t.importance_weight * t.baseline_p90_wait_s for t in trs) / w_sum
        o_p90 = sum(t.importance_weight * t.optimized_p90_wait_s for t in trs) / w_sum
        b_nm = sum(t.importance_weight * t.baseline_near_miss_rate for t in trs) / w_sum
        o_nm = sum(t.importance_weight * t.optimized_near_miss_rate for t in trs) / w_sum
        saved_s = b_wait - o_wait
        hubs_before_after.append(
            {
                "hub_id": h.hub_id,
                "name_bg": h.name_bg,
                "name_en": h.name_en,
                "lat": h.lat,
                "lon": h.lon,
                "is_metro_hub": h.is_metro_hub,
                "metro_lines": h.metro_lines,
                "surface_routes": h.surface_routes,
                "transfer_pair_count": len(trs),
                "baseline_mean_wait_s": round(b_wait, 1),
                "optimized_mean_wait_s": round(o_wait, 1),
                "wait_saved_s": round(saved_s, 1),
                "wait_saved_pct": round(100.0 * saved_s / max(b_wait, 1.0), 1),
                "baseline_p90_wait_s": round(b_p90, 1),
                "optimized_p90_wait_s": round(o_p90, 1),
                "baseline_near_miss_pct": round(100.0 * b_nm, 1),
                "optimized_near_miss_pct": round(100.0 * o_nm, 1),
            }
        )
    hubs_before_after.sort(key=lambda h: (h["is_metro_hub"], h["wait_saved_s"]), reverse=True)

    # Enrich transfer cards with HH:MM:SS formatted sample timelines for interactive widgets
    transfer_cards: list[dict[str, Any]] = []
    for tr in opt.transfer_results:
        item = tr.model_dump()
        item["baseline_incoming_hhmmss"] = [format_gtfs_time(s) for s in tr.baseline_incoming_s]
        item["optimized_incoming_hhmmss"] = [format_gtfs_time(s) for s in tr.optimized_incoming_s]
        item["baseline_outgoing_hhmmss"] = [format_gtfs_time(s) for s in tr.baseline_outgoing_s]
        item["optimized_outgoing_hhmmss"] = [format_gtfs_time(s) for s in tr.optimized_outgoing_s]
        transfer_cards.append(item)

    bundle: dict[str, Any] = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "project": "Sofia Zero-Budget Timetable Optimizer (Phase 1)",
            "city": "Sofia, Bulgaria",
            "agency": "Център за градска мобилност (ЦГМ)",
            "data_source": "100% Open GTFS & GTFS-RT (gtfs.sofiatraffic.bg)",
            "gtfs_snapshot_date": etl.static_snapshot_date,
            "service_date": opt.service_date,
            "date_resolution_note": audit.date_resolution_note,
            "calibration_mode": opt.calibration_mode,
            "calibration_reason": etl.rt_telemetry.calibration_reason,
            "active_trips_total": audit.active_trips_total,
            "active_routes_total": audit.active_routes_total,
            "active_surface_routes_rush": audit.active_surface_routes_rush,
            "rush_windows": [
                {"name": w.name, "label": w.label, "start_sec": w.start_sec, "end_sec": w.end_sec}
                for w in audit.windows
            ],
            "train_scenarios": opt.train_scenarios,
            "val_scenarios": opt.val_scenarios,
            "cpsat_status": opt.cpsat_status,
            "cpsat_solve_time_s": opt.cpsat_solve_time_s,
            "stochastic_solve_time_s": opt.stochastic_solve_time_s,
        },
        "headline_gains": opt.headline_gains,
        "solver_stages": {k: v.model_dump() for k, v in opt.stages.items()},
        "fleet_neutral_proof": opt.fleet_neutral_proof.model_dump(),
        "rt_telemetry": etl.rt_telemetry.model_dump(exclude={"route_stats"}),
        "hubs": hubs_before_after,
        "top_10_quick_wins": opt.top_10_quick_wins,
        "transfers": transfer_cards,
        "corridors": [c.model_dump() for c in opt.corridor_results],
        "route_shifts": [s.model_dump() for s in opt.route_shifts],
        "runtime_recalibration": [r.model_dump() for r in opt.runtime_recalibration],
    }

    target = out_dir / "showcase_bundle.json"
    _atomic_write_text(target, json.dumps(bundle, indent=2, ensure_ascii=False) + "\n")
    return target


def export_gtfs_patch(
    con: duckdb.DuckDBPyConnection,
    opt: OptimizationResult,
    out_dir: Path,
    preview_max_rows: int = 50000,
) -> dict[str, Path]:
    """Export ЦГМ/SofiaPlan-ready GTFS shift CSV and valid patched `stop_times.txt` preview."""
    patch_dir = out_dir.expanduser().resolve() / "gtfs_patch"
    patch_dir.mkdir(parents=True, exist_ok=True)

    # 1) Route shift table (`stop_times_shifts.csv`)
    shifts_csv = patch_dir / "stop_times_shifts.csv"
    shift_map: dict[str, int] = {}
    with open(shifts_csv, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "route_id",
                "route_short_name",
                "mode",
                "route_label",
                "shift_sec",
                "shift_min",
                "shift_steps_30s",
                "rush_headway_s",
                "max_allowed_shift_s",
                "trips_shifted",
                "blocks_count",
                "first_trip_before",
                "first_trip_after",
                "last_trip_before",
                "last_trip_after",
                "min_block_layover_before_s",
                "min_block_layover_after_s",
                "fleet_neutral",
            ]
        )
        for d in opt.route_shifts:
            shift_map[d.route_id] = d.shift_sec
            writer.writerow(
                [
                    d.route_id,
                    d.route_short_name,
                    d.mode,
                    d.route_label,
                    d.shift_sec,
                    round(d.shift_sec / 60.0, 2),
                    d.shift_steps_30s,
                    d.rush_headway_s,
                    d.max_allowed_shift_s,
                    d.trips_shifted,
                    d.blocks_count,
                    d.first_trip_before,
                    d.first_trip_after,
                    d.last_trip_before,
                    d.last_trip_after,
                    d.min_block_layover_before_s if d.min_block_layover_before_s is not None else "",
                    d.min_block_layover_after_s if d.min_block_layover_after_s is not None else "",
                    "TRUE" if opt.fleet_neutral_proof.verified else "FALSE",
                ]
            )

    # 2) Valid GTFS patched `stop_times_preview.txt` for shifted rush-hour trips
    shifted_rids = [(rid, sec) for rid, sec in shift_map.items() if sec != 0]
    preview_txt = patch_dir / "stop_times_preview.txt"

    if shifted_rids:
        con.execute("CREATE OR REPLACE TEMP TABLE route_shift_patch (route_id VARCHAR, shift_sec INTEGER)")
        con.executemany("INSERT INTO route_shift_patch VALUES (?, ?)", shifted_rids)

        rows = con.execute(
            f"""
            WITH shifted_rush_trips AS (
                SELECT DISTINCT st.trip_id, p.shift_sec
                FROM active_stop_times st
                JOIN route_shift_patch p ON p.route_id = st.route_id
                WHERE (st.departure_sec BETWEEN 27000 AND 34200)
                   OR (st.departure_sec BETWEEN 61200 AND 70200)
            )
            SELECT
                st.trip_id,
                st.arrival_sec + srt.shift_sec AS new_arr_sec,
                st.departure_sec + srt.shift_sec AS new_dep_sec,
                st.stop_id,
                st.stop_sequence
            FROM active_stop_times st
            JOIN shifted_rush_trips srt ON srt.trip_id = st.trip_id
            ORDER BY st.route_id, st.trip_id, st.stop_sequence
            LIMIT {int(preview_max_rows)}
            """
        ).fetchall()
    else:
        rows = []

    with open(preview_txt, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "trip_id",
                "arrival_time",
                "departure_time",
                "stop_id",
                "stop_sequence",
                "stop_headsign",
                "pickup_type",
                "drop_off_type",
                "shape_dist_traveled",
                "timepoint",
            ]
        )
        for trip_id, arr_s, dep_s, stop_id, seq in rows:
            writer.writerow(
                [
                    trip_id,
                    format_gtfs_time(int(arr_s)),
                    format_gtfs_time(int(dep_s)),
                    stop_id,
                    int(seq),
                    "",
                    "",
                    "",
                    "",
                    0,
                ]
            )

    return {
        "stop_times_shifts_csv": shifts_csv,
        "stop_times_preview_txt": preview_txt,
    }
