# Sofia Zero-Budget Timetable Optimizer (Phase 1)

**100% open data. Zero Level 3 / ЗДОИ bureaucracy. Zero extra buses.**

Phase 1 timetable auditing and fleet-neutral synchronization engine for Sofia public transport (**Център за градска мобилност — ЦГМ**), built directly on open static GTFS and live GTFS-RT Parquet telemetry captured by [`sofia-transit-collector`](../sofia-transit-collector).

---

## Core Architecture

```
src/sofia_optimizer/
├── gtfs_utils.py   # String-safe GTFS zip -> DuckDB loader, auto-weekday resolver, EN translations
├── models.py       # Pydantic v2 schemas for ETL, audit, optimization, fleet proof & showcase bundle
├── metrics.py      # Vectorized NumPy transfer wait, near-miss, corridor EWT & correlated delay tensors
├── etl.py          # Module 1: DuckDB empirical ETL, hybrid GPS/trip_updates arrivals, crowding/congestion audit
├── audit.py        # Module 2: Sofia hub transfer audit + shared multi-line corridor clumping discovery
├── optimizer.py    # Module 3: Two-stage Zero-New-Bus solver (OR-Tools CP-SAT -> Vectorized Monte Carlo)
├── exporter.py     # Module 4: showcase_bundle.json + ЦГМ GTFS patch CSV / stop_times_preview.txt
└── cli.py          # Typer CLI (`sofia-opt audit`, `sofia-opt optimize`)
```

### Zero-New-Bus Mathematical Guarantee
- **Metro (`M1–M4`, `route_type=1`)** is strictly locked at `δ = 0s` as the fixed rapid-transit anchor.
- Every active surface route `r` receives a rigid integer phase shift `δ_r ∈ [-H_r/2, +H_r/2]` (in **30-second steps**, capped at ±15 min).
- Because every non-empty `block_id` in Sofia's GTFS belongs strictly to one route, shifting all trips of route `r` rigidly preserves:
  - **Exact trip count** (`delta = 0`)
  - **Exact distinct vehicle blocks & peak simultaneous vehicles** (**0 extra buses, trams, or trolleybuses**)
  - **Exact internal block turnarounds & terminal layovers** (`0` violations)
  - **Exact route headways** (`0.0s` max error)
  - **Exact tram track gauge assignments** (1009mm narrow vs. 1435mm standard)

---

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install --no-build-isolation --no-deps -e .

# Run unit tests (standalone synthetic Sofia GTFS + RT fixtures)
pytest -v

# Audit Sofia hubs & joint corridors on auto-detected normal weekday
sofia-opt audit --data-dir /path/to/collector/data --date auto-weekday --out outputs/

# Run full two-stage optimization (500 train + 500 held-out out-of-sample scenarios)
sofia-opt optimize --data-dir /path/to/collector/data --date auto-weekday --scenarios 500 --out outputs/
```

---

## Live Dry-Run Verification (Sofia GTFS Snapshot `2026-12-27`, Weekday `2027-01-04`)

### 1. Live Sofia GTFS-RT Telemetry Audit (`2026-12-27` capture)
- **`vehicle_positions`**: 1,474 rows across 377 active vehicles (109 routes)
  - **`occupancy_status` (96.1% populated!)**: `MANY_SEATS_AVAILABLE` 64.4% (949), `EMPTY` 19.9% (293), `FEW_SEATS_AVAILABLE` 10.7% (158), `NO_DATA_AVAILABLE` 3.9% (57), `STANDING_ROOM_ONLY` 1.1% (17)
  - **`congestion_level` (83.5% populated!)**: `RUNNING_SMOOTHLY` 56.3% (830), `UNKNOWN` 16.6% (244), `STOP_AND_GO` 13.0% (191), `SEVERE_CONGESTION` 7.3% (107), `CONGESTION` 6.9% (102)
- **`trip_updates`**: 49,563 rows (817 trips) with **100.0% join rate** to static `stop_times.txt` on `(trip_id, stop_id)`
- Calibration mode automatically marked `dry_run_calibrated` (short weekend/holiday capture; seamlessly switches to `empirical_rt` once multi-day weekday rush Parquet data accumulates).

### 2. Out-of-Sample Optimization Results (`2027-01-04` Monday, 16,280 trips, `N_val = 500` held-out scenarios)

| Metric (Out-of-Sample Held-Out Validation) | Baseline | Optimized (0 Extra Buses) | Improvement |
|---|---:|---:|---:|
| Composite Stochastic Objective (`val_obj`) | 929.35 | 885.90 | **-4.7%** |
| Weighted Mean Transfer Wait (55 hubs, 260 pairs) | 475.4s (7.92m) | 464.3s (7.74m) | **-11.1s (-2.3%)** |
| Weighted P90 Transfer Wait | 881.1s | 866.5s | **-1.7%** |
| `>= 10-Min` Missed-Connection Tail Rate | 30.98% | 29.75% | **-4.0% rel** |
| Near-Miss Rate (`< 3 min` behind departure) | 23.40% | 21.75% | **-7.1% rel** |
| Joint-Corridor Scheduled EWT (36 corridors) | 31.4s | 25.0s | **-20.4%** |
| Joint-Corridor Stochastic EWT | 38.1s | 34.3s | **-10.0%** |
| Extra Vehicles Required | 0 | **0 (`verified=True`)** | **100% Fleet-Neutral** |

### 3. Selected Real Sofia Quick Wins (0 Extra Buses)
- **Beli Dunav (AM Rush)**: `Tram 6 → Metro M2` (`Tram 6 -2.5 min`): **4.1m → 2.4m (-41.5%)**, near-miss **72% → 22%**
- **Vasil Levski Stadium (AM Rush)**: `Metro M1 → Tram 15` (`Tram 15 -3.0 min`): **10.6m → 8.9m (-16.2%)**, near-miss **28% → 8%**
- **Konstantin Velichkov (AM Rush)**: `Metro M1 → Tram 13` (`Tram 13 -1.5 min`): **6.8m → 5.5m (-19.2%)**
- **Bulgaria Blvd (PM Rush)**: `Trolley 9 → Trolley 8`: **8.3m → 6.4m (-22.7%)**, near-miss **28% → 8%**
- **Ovcha Kupel (AM Rush)**: `Tram 11 → Trolley 60`: **11.2m → 9.3m (-17.2%, -115.8s)**
- **Lavov Most Sq → Central Railway Station Corridor (8 bus lines)**: Scheduled EWT **54.4s → 21.8s (-59.9%)**, Stochastic EWT **50.2s → 36.1s (-28.2%)**
- **Pl. Makedoniya → Pl. Zhurnalist Corridor (5 tram lines)**: Scheduled EWT **39.8s → 23.0s (-42.2%)**, Stochastic EWT **46.4s → 31.7s (-31.8%)**
- **SU Sv. Kliment Ohridski → SK CSKA Corridor (Tsarigradsko Shose, 5 lines)**: Scheduled EWT **52.3s → 34.0s (-35.0%)**, Stochastic EWT **51.2s → 40.7s (-20.6%)**

---

## Outputs Generated (gitignored under `outputs/`)

1. `outputs/showcase_bundle.json`: Frontend-ready JSON powering the Sofia Transfer Pulse Map, Interactive Timeline, "Check Your Own Transfer" widget, and Top-10 Quick Wins.
2. `outputs/audit_report.json`: Detailed Module 1 + Module 2 audit report (RT telemetry, segment drift, hub & corridor diagnostics).
3. `outputs/gtfs_patch/stop_times_shifts.csv`: Route-level shift manifest with fleet-neutrality proof and before/after first & last trip times.
4. `outputs/gtfs_patch/stop_times_preview.txt`: Valid GTFS `stop_times.txt` preview for shifted rush-hour trips ready for ЦГМ / SofiaPlan review.
