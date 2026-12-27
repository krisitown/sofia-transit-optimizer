"""Command-line interface (`sofia-opt`) for Sofia Zero-Budget Timetable Optimizer."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import duckdb
import typer
from rich.console import Console
from rich.table import Table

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
from sofia_optimizer.models import DEFAULT_RUSH_WINDOWS
from sofia_optimizer.optimizer import optimize_timetable

app = typer.Typer(
    name="sofia-opt",
    help="Sofia Zero-Budget Timetable Optimizer (Phase 1 — 100% Open GTFS & GTFS-RT)",
    no_args_is_help=True,
)
console = Console()


def _load_pipeline_context(
    data_dir: Path | None,
    gtfs_zip: Path | None,
    date_spec: str,
) -> tuple[duckdb.DuckDBPyConnection, Path, str | None, str, str]:
    zip_path, snapshot_date = find_static_gtfs_zip(data_dir=data_dir, gtfs_zip=gtfs_zip)
    con = duckdb.connect(":memory:")
    load_gtfs_into_duckdb(con, zip_path)
    resolved = resolve_service_date(con, requested_date=date_spec, snapshot_date=snapshot_date)
    materialize_active_schedule(con, resolved.service_date_gtfs)
    return con, zip_path, snapshot_date, resolved.service_date_iso, resolved.note


def _print_rt_summary(etl_res) -> None:
    rt = etl_res.rt_telemetry
    console.print(
        f"\n[bold cyan]Live RT Telemetry[/bold cyan]  mode=[bold]{etl_res.calibration_mode}[/bold]  "
        f"VP={rt.vp_rows:,} rows ({rt.vp_distinct_vehicles} vehicles, {rt.vp_time_span_minutes:.1f} min)  "
        f"TU={rt.tu_rows:,} rows (static join {rt.tu_static_join_rate_pct:.1f}%)"
    )
    if rt.occupancy_distribution:
        occ_str = ", ".join(f"{b.label}={b.count} ({b.share_pct:.1f}%)" for b in rt.occupancy_distribution[:5])
        console.print(f"  [dim]occupancy_status ({rt.occupancy_populated_pct:.1f}% populated):[/dim] {occ_str}")
    if rt.congestion_distribution:
        cong_str = ", ".join(f"{b.label}={b.count} ({b.share_pct:.1f}%)" for b in rt.congestion_distribution[:5])
        console.print(f"  [dim]congestion_level ({rt.congestion_populated_pct:.1f}% populated):[/dim] {cong_str}")


@app.command()
def audit(
    data_dir: Optional[Path] = typer.Option(
        None, "--data-dir", help="Collector data dir containing static/YYYY-MM-DD/gtfs.zip & realtime/"
    ),
    gtfs_zip: Optional[Path] = typer.Option(
        None, "--gtfs-zip", help="Direct path to static gtfs.zip (optional if --data-dir is given)"
    ),
    date: str = typer.Option(
        "auto-weekday", "--date", help="Target service date YYYY-MM-DD or 'auto-weekday'"
    ),
    scenarios: int = typer.Option(
        250, "--scenarios", min=50, max=5000, help="Monte Carlo scenarios when empirical weekday RT data is present"
    ),
    max_transfers: int = typer.Option(
        260, "--max-transfers", min=20, max=2000, help="Maximum hub transfer pairs to audit"
    ),
    require_empirical_rt: bool = typer.Option(
        False,
        "--require-empirical-rt",
        help="Fail loudly if real non-holiday weekday rush-hour GTFS-RT data is missing or insufficient",
    ),
    out: Path = typer.Option(Path("outputs"), "--out", help="Output directory for JSON audit report"),
) -> None:
    """Run Module 1 (DuckDB Empirical ETL) + Module 2 (Transfer & Corridor Audit)."""
    if data_dir is None and gtfs_zip is None:
        raise typer.BadParameter("Provide either --data-dir or --gtfs-zip.")

    con, zip_path, snap_date, svc_iso, note = _load_pipeline_context(data_dir, gtfs_zip, date)
    try:
        console.print(f"[bold green]Loaded Sofia GTFS[/bold green]: {zip_path}")
        console.print(f"  {note}")

        etl_res = run_empirical_etl(
            con=con,
            gtfs_zip_path=zip_path,
            static_snapshot_date=snap_date,
            target_service_date=svc_iso,
            data_dir=data_dir,
        )
        _print_rt_summary(etl_res)

        if require_empirical_rt and etl_res.calibration_mode != "empirical_rt":
            console.print(f"[bold red]ERROR:[/bold red] --require-empirical-rt set, but {etl_res.rt_telemetry.calibration_reason}")
            raise typer.Exit(code=2)

        audit_res = run_full_audit(
            con=con,
            etl=etl_res,
            service_date_iso=svc_iso,
            date_resolution_note=note,
            windows=DEFAULT_RUSH_WINDOWS,
            audit_scenarios=scenarios,
            max_transfers=max_transfers,
        )
        out_path = export_audit_report(etl_res, audit_res, out)

        sm = audit_res.summary_metrics
        console.print(
            f"\n[bold cyan]Audit Summary ({svc_iso}, {etl_res.calibration_mode})[/bold cyan]: "
            f"{sm['hubs_audited']} hubs ({sm['metro_hubs_audited']} Metro), "
            f"{sm['transfer_pairs_audited']} transfer pairs, {sm['corridors_audited']} joint corridors"
        )
        console.print(
            f"  Weighted rush transfer wait: scheduled={sm['weighted_scheduled_wait_s']:.1f}s | "
            f"evaluated mean={sm['weighted_stochastic_mean_wait_s']:.1f}s | "
            f"P90={sm['weighted_stochastic_p90_wait_s']:.1f}s | "
            f"near-miss={100.0 * sm['weighted_near_miss_rate']:.1f}%"
        )
        console.print(
            f"  Weighted joint-corridor EWT: scheduled={sm['weighted_scheduled_corridor_ewt_s']:.1f}s | "
            f"evaluated={sm['weighted_stochastic_corridor_ewt_s']:.1f}s | "
            f"clumping={100.0 * sm['weighted_corridor_clumping_index']:.1f}%"
        )
        console.print(f"\n[bold green]Wrote audit report[/bold green]: {out_path}")
    finally:
        con.close()


@app.command()
def optimize(
    data_dir: Optional[Path] = typer.Option(
        None, "--data-dir", help="Collector data dir containing static/YYYY-MM-DD/gtfs.zip & realtime/"
    ),
    gtfs_zip: Optional[Path] = typer.Option(
        None, "--gtfs-zip", help="Direct path to static gtfs.zip (optional if --data-dir is given)"
    ),
    date: str = typer.Option(
        "auto-weekday", "--date", help="Target service date YYYY-MM-DD or 'auto-weekday'"
    ),
    scenarios: int = typer.Option(
        500, "--scenarios", min=50, max=5000, help="Correlated Monte Carlo scenarios (used only when empirical weekday RT exists)"
    ),
    max_transfers: int = typer.Option(
        260, "--max-transfers", min=20, max=2000, help="Maximum hub transfer pairs to include"
    ),
    cpsat_seconds: float = typer.Option(
        6.0, "--cpsat-seconds", min=1.0, max=60.0, help="Time limit for Stage 1 OR-Tools CP-SAT warm-start"
    ),
    require_empirical_rt: bool = typer.Option(
        False,
        "--require-empirical-rt",
        help="Fail loudly if real non-holiday weekday rush-hour GTFS-RT data is missing or insufficient",
    ),
    out: Path = typer.Option(Path("outputs"), "--out", help="Output directory for showcase bundle & GTFS patch"),
) -> None:
    """Run full Phase 1 pipeline: ETL -> Audit -> CP-SAT + Empirical Optimizer -> Exports."""
    if data_dir is None and gtfs_zip is None:
        raise typer.BadParameter("Provide either --data-dir or --gtfs-zip.")

    con, zip_path, snap_date, svc_iso, note = _load_pipeline_context(data_dir, gtfs_zip, date)
    try:
        console.print(f"[bold green]Loaded Sofia GTFS[/bold green]: {zip_path}")
        console.print(f"  {note}")

        etl_res = run_empirical_etl(
            con=con,
            gtfs_zip_path=zip_path,
            static_snapshot_date=snap_date,
            target_service_date=svc_iso,
            data_dir=data_dir,
        )
        _print_rt_summary(etl_res)

        if require_empirical_rt and etl_res.calibration_mode != "empirical_rt":
            console.print(f"[bold red]ERROR:[/bold red] --require-empirical-rt set, but {etl_res.rt_telemetry.calibration_reason}")
            raise typer.Exit(code=2)

        audit_res = run_full_audit(
            con=con,
            etl=etl_res,
            service_date_iso=svc_iso,
            date_resolution_note=note,
            windows=DEFAULT_RUSH_WINDOWS,
            audit_scenarios=min(scenarios, 250),
            max_transfers=max_transfers,
        )

        opt_res = optimize_timetable(
            con=con,
            etl=etl_res,
            audit=audit_res,
            n_scenarios=scenarios,
            val_scenarios=scenarios,
            cpsat_time_limit_s=cpsat_seconds,
        )

        audit_path = export_audit_report(etl_res, audit_res, out)
        bundle_path = export_showcase_bundle(etl_res, audit_res, opt_res, out)
        patch_paths = export_gtfs_patch(con, opt_res, out)

        # Print concise executive table
        hg = opt_res.headline_gains
        mode_desc = (
            f"Empirical RT, N_val={opt_res.val_scenarios}"
            if opt_res.calibration_mode == "empirical_rt"
            else "Pure Official GTFS Schedule, 0 synthetic delays"
        )
        table = Table(title=f"Sofia Zero-Budget Optimization ({svc_iso} · {mode_desc})")
        table.add_column("Metric", style="bold")
        table.add_column("Baseline", justify="right")
        table.add_column("Optimized (0 Extra Buses)", justify="right", style="green")
        table.add_column("Improvement", justify="right", style="cyan")

        table.add_row(
            "Weighted Mean Transfer Wait",
            f"{hg['weighted_mean_wait_before_s']:.1f}s ({hg['weighted_mean_wait_before_s']/60:.2f}m)",
            f"{hg['weighted_mean_wait_after_s']:.1f}s ({hg['weighted_mean_wait_after_s']/60:.2f}m)",
            f"-{hg['weighted_mean_wait_saved_s']:.1f}s (-{hg['weighted_mean_wait_reduction_pct']:.1f}%)",
        )
        table.add_row(
            "Weighted P90 Transfer Wait",
            f"{hg['weighted_p90_wait_before_s']:.1f}s",
            f"{hg['weighted_p90_wait_after_s']:.1f}s",
            f"-{hg['weighted_p90_wait_reduction_pct']:.1f}%",
        )
        table.add_row(
            ">= 10-Min Tail Miss Rate",
            f"{hg['tail_miss_10m_before_pct']:.2f}%",
            f"{hg['tail_miss_10m_after_pct']:.2f}%",
            f"-{hg['tail_miss_10m_relative_reduction_pct']:.1f}% rel",
        )
        table.add_row(
            "Near-Miss Rate (< 3 min)",
            f"{hg['near_miss_before_pct']:.2f}%",
            f"{hg['near_miss_after_pct']:.2f}%",
            f"-{hg['near_miss_relative_reduction_pct']:.1f}% rel",
        )
        table.add_row(
            "Corridor Scheduled EWT",
            f"{hg['corridor_sched_ewt_before_s']:.1f}s",
            f"{hg['corridor_sched_ewt_after_s']:.1f}s",
            f"-{hg['corridor_sched_ewt_reduction_pct']:.1f}%",
        )
        if opt_res.calibration_mode == "empirical_rt":
            table.add_row(
                "Corridor Stochastic EWT",
                f"{hg['corridor_stoch_ewt_before_s']:.1f}s",
                f"{hg['corridor_stoch_ewt_after_s']:.1f}s",
                f"-{hg['corridor_stoch_ewt_reduction_pct']:.1f}%",
            )
        table.add_row(
            "Extra Vehicles Required",
            "0",
            f"{hg['extra_vehicles_required']} (verified={hg['fleet_neutral_verified']})",
            "100% Fleet-Neutral",
        )
        console.print()
        console.print(table)

        fp = opt_res.fleet_neutral_proof
        lay_str = (
            f"{fp.min_transition_layover_before_s / 60.0:.1f}→{fp.min_transition_layover_after_s / 60.0:.1f}m"
            if fp.min_transition_layover_before_s is not None and fp.min_transition_layover_after_s is not None
            else "n/a"
        )
        console.print(
            f"\n[bold]Solver[/bold]: CP-SAT ({opt_res.cpsat_status}, {opt_res.cpsat_solve_time_s:.2f}s) -> "
            f"Refinement ({opt_res.stochastic_solve_time_s:.2f}s) | "
            f"Mode: {opt_res.calibration_mode} | "
            f"Regime: AM/PM 60s (Midday 0m) | "
            f"Routes shifted: {fp.routes_shifted_count} (AM={fp.routes_shifted_am_count}, PM={fp.routes_shifted_pm_count}) | "
            f"Min transition layover: {lay_str} | "
            f"Metro locked: {', '.join(fp.metro_routes_locked)}"
        )
        console.print(f"[bold green]Outputs written[/bold green]:")
        console.print(f"  - {bundle_path}")
        console.print(f"  - {audit_path}")
        console.print(f"  - {patch_paths['stop_times_shifts_csv']}")
        console.print(f"  - {patch_paths['stop_times_preview_txt']}")
    finally:
        con.close()


def main() -> None:
    app()


if __name__ == "__main__":
    main()
