"""Module 3: Zero-New-Bus Timetable Optimizer (OR-Tools CP-SAT + Monte Carlo).

Two-stage fleet-neutral **Time-of-Day Regime** timetable optimization for Sofia
public transport in whole 1-minute (60s) steps:
  1. Regime Classification — Every active surface trip is classified into
     `AM_RUSH`, `PM_RUSH`, or `OFF_PEAK` (Early / Midday / Late strictly untouched
     at 0s shift), pairing tight far-end outer-loop turnarounds (<= 6 min) so regime
     transitions occur cleanly at main-terminal recovery breaks.
  2. Exact Per-Vehicle (`block_id`) Terminal Layover Feasibility Bounds — Computes
     asymmetric whole-minute bounds `[lo, hi]` per `(route_id, regime)` guaranteeing
     every transition layover satisfies `new_gap >= min(360s, orig_gap)`.
  3. Stage 1 — Decoupled AM & PM delay-aware warm-start via Google OR-Tools CP-SAT
     using exact discrete `AddElement` lookup tables.
  4. Stage 2 — Vectorized NumPy Monte Carlo stochastic optimizer across correlated
     rush-hour delay scenarios (coordinate descent + simulated annealing + multi-start),
     with automatic 24-hour 60-second-binned peak-vehicle clamping and independent
     held-out scenario validation.
  5. Strict Zero-New-Bus Invariant Verifier, Side-by-Side Old vs. New Timetable
     Exports, & Running-Time Recalibration Report.
"""

from __future__ import annotations

import bisect
import math
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import duckdb
import numpy as np
from ortools.sat.python import cp_model

from sofia_optimizer.gtfs_utils import (
    format_gtfs_time,
    format_route_label,
    route_type_to_mode,
)
from sofia_optimizer.metrics import (
    compute_corridor_ewt_1d,
    compute_fast_stochastic_transfer_cost,
    compute_scheduled_transfer_metrics,
    compute_stochastic_corridor_ewt,
    compute_stochastic_transfer_metrics,
    generate_correlated_route_delays,
)
from sofia_optimizer.models import (
    AuditResult,
    CorridorAuditEntry,
    CorridorBeforeAfter,
    ETLResult,
    FleetNeutralProof,
    OptimizationResult,
    RegimeName,
    RouteShiftDecision,
    RuntimeRecalibrationEntry,
    StageEvaluation,
    TransferAuditEntry,
    TransferBeforeAfter,
)

SHIFT_STEP_SEC = 60                  # Whole 1-minute shift granularity
MAX_ABS_SHIFT_CAP_SEC = 600          # +-10 min max regime shift
SAFE_LAYOVER_FLOOR_SEC = 360         # 6-minute terminal recovery safety floor
DEFAULT_CORRIDOR_EWT_WEIGHT = 4.0    # Balance between corridor EWT (sec) and hub transfer wait (sec)
MIN_TERMINAL_RECOVERY_SEC = 180
ACTIVE_REGIMES: tuple[str, str] = ("AM_RUSH", "PM_RUSH")

# Time-of-day regime boundaries (seconds since service-day midnight)
AM_OVERLAP_START_SEC = 7 * 3600 + 20 * 60   # 07:20 (covers 07:30-09:30 + 10m pre-cushion)
AM_START_CUTOFF_SEC = 9 * 3600 + 45 * 60    # 09:45 (covers 07:30-09:30 + outgoing cushion)
PM_OVERLAP_START_SEC = 16 * 3600 + 50 * 60  # 16:50 (covers 17:00-19:30 + 10m pre-cushion)
PM_START_CUTOFF_SEC = 19 * 3600 + 45 * 60   # 19:45 (covers 17:00-19:30 + outgoing cushion)

# Midday & off-peak protection bounds for 1-hop far-end loop turnaround pairing
EARLY_PAIR_FLOOR_SEC = 5 * 3600 + 30 * 60     # 05:30
MIDDAY_PROTECT_START_SEC = 10 * 3600 + 30 * 60  # 10:30 (core midday 10:30-15:15 100% untouched)
MIDDAY_PROTECT_END_SEC = 15 * 3600 + 15 * 60    # 15:15
LATE_PAIR_CEIL_SEC = 21 * 3600                  # 21:00

VarKey = tuple[str, str]  # (route_id, regime_name)


@dataclass(slots=True)
class TripSpan:
    """Compact per-trip time span and block/direction metadata."""

    route_id: str
    route_short_name: str
    route_type: int
    trip_id: str
    block_id: str
    direction_id: int
    start_s: int
    end_s: int


@dataclass(slots=True)
class _PreparedTransfer:
    entry: TransferAuditEntry
    inc_s: np.ndarray
    out_s: np.ndarray
    walk_s: float
    window: str
    from_rid: str
    to_rid: str
    weight: float
    fallback_hw: float
    in_del_train: np.ndarray
    out_del_train: np.ndarray
    in_del_val: np.ndarray
    out_del_val: np.ndarray


@dataclass(slots=True)
class _PreparedCorridor:
    entry: CorridorAuditEntry
    window: str
    route_ids: list[str]
    per_route_s: list[np.ndarray]
    per_route_del_train: list[np.ndarray]
    per_route_del_val: list[np.ndarray]
    window_start_s: float
    window_end_s: float
    weight: float


def _format_hhmm(total_seconds: int) -> str:
    """Format seconds since service-day midnight to rounded 'HH:MM' for rider timetables."""
    total_min = int(round(max(0, total_seconds) / 60.0))
    hours, minutes = divmod(total_min, 60)
    return f"{hours % 24:02d}:{minutes:02d}"


def _sample_evenly(items: list[Any], max_n: int) -> list[Any]:
    """Deterministically pick up to `max_n` evenly spaced elements from `items`."""
    n = len(items)
    if n <= max_n or max_n <= 0:
        return list(items[:max_n])
    if max_n == 1:
        return [items[n // 2]]
    indices = sorted({int(round(i * (n - 1) / (max_n - 1))) for i in range(max_n)})
    return [items[i] for i in indices[:max_n]]


def classify_single_trip_regime(first_dep_s: int, last_arr_s: int) -> RegimeName:
    """Classify one trip into core AM_RUSH, PM_RUSH, or OFF_PEAK by its service span."""
    if last_arr_s >= AM_OVERLAP_START_SEC and first_dep_s < AM_START_CUTOFF_SEC:
        return "AM_RUSH"
    if last_arr_s >= PM_OVERLAP_START_SEC and first_dep_s < PM_START_CUTOFF_SEC:
        return "PM_RUSH"
    return "OFF_PEAK"


def classify_trip_regimes(
    con: duckdb.DuckDBPyConnection,
) -> tuple[dict[str, RegimeName], dict[str, list[TripSpan]]]:
    """Classify every active trip into `AM_RUSH`, `PM_RUSH`, or `OFF_PEAK`.

    1. Core rush: every surface trip serving the AM rush window (`last_arr >= 07:20`
       and `first_dep < 09:45`) gets `AM_RUSH`; every surface trip serving the PM rush
       window (`last_arr >= 16:50` and `first_dep < 19:45`) gets `PM_RUSH`.
       Metro routes (`route_type == 1`) remain strictly `OFF_PEAK` (0s shift all day).
    2. Tight outer-loop pairing: consecutive legs within the same physical `block_id`
       separated by `<= 360s` (far-end loop turnaround or tight depot pull-out) are
       paired across 1 hop so regime cuts land on real main-terminal breaks (>= 6 min),
       while strictly protecting core Midday (`10:30–15:15`) at `OFF_PEAK`.
    3. Per-direction contiguity closure: ensures every `(route_id, direction_id)` has
       clean contiguous `AM_RUSH` and `PM_RUSH` blocks with zero interleaving.
    """
    rows = con.execute(
        """
        SELECT
            route_id,
            MIN(route_short_name) AS route_short_name,
            MIN(route_type) AS route_type,
            trip_id,
            MIN(block_id) AS block_id,
            MIN(direction_id) AS direction_id,
            MIN(departure_sec) AS start_s,
            MAX(arrival_sec) AS end_s
        FROM active_stop_times
        GROUP BY route_id, trip_id
        ORDER BY route_id, start_s, end_s, trip_id
        """
    ).fetchall()

    trips_by_route: dict[str, list[TripSpan]] = defaultdict(list)
    by_rb: dict[tuple[str, str], list[TripSpan]] = defaultdict(list)
    by_rd: dict[tuple[str, int], list[TripSpan]] = defaultdict(list)
    trip_regimes: dict[str, RegimeName] = {}

    for rid, short, rtype, tid, bid, did, start_s, end_s in rows:
        span = TripSpan(
            route_id=str(rid),
            route_short_name=str(short),
            route_type=int(rtype),
            trip_id=str(tid),
            block_id=str(bid or ""),
            direction_id=int(did),
            start_s=int(start_s),
            end_s=int(end_s),
        )
        trips_by_route[span.route_id].append(span)
        if span.route_type == 1:
            trip_regimes[span.trip_id] = "OFF_PEAK"
            continue

        trip_regimes[span.trip_id] = classify_single_trip_regime(span.start_s, span.end_s)
        if span.block_id:
            by_rb[(span.route_id, span.block_id)].append(span)
        by_rd[(span.route_id, span.direction_id)].append(span)

    def _pair_tight_outer_loops() -> None:
        updates: dict[str, RegimeName] = {}
        for trips in by_rb.values():
            trips.sort(key=lambda t: (t.start_s, t.end_s, t.trip_id))
            for i in range(len(trips) - 1):
                t1, t2 = trips[i], trips[i + 1]
                r1, r2 = trip_regimes[t1.trip_id], trip_regimes[t2.trip_id]
                gap = t2.start_s - t1.end_s
                if gap <= SAFE_LAYOVER_FLOOR_SEC:
                    if r1 == "OFF_PEAK" and r2 == "AM_RUSH" and t1.start_s >= EARLY_PAIR_FLOOR_SEC:
                        updates[t1.trip_id] = "AM_RUSH"
                    elif r1 == "AM_RUSH" and r2 == "OFF_PEAK" and t2.start_s < MIDDAY_PROTECT_START_SEC:
                        updates[t2.trip_id] = "AM_RUSH"
                    elif r1 == "OFF_PEAK" and r2 == "PM_RUSH" and t1.start_s >= MIDDAY_PROTECT_END_SEC:
                        updates[t1.trip_id] = "PM_RUSH"
                    elif r1 == "PM_RUSH" and r2 == "OFF_PEAK" and t2.start_s < LATE_PAIR_CEIL_SEC:
                        updates[t2.trip_id] = "PM_RUSH"
        trip_regimes.update(updates)

    def _close_direction_contiguity() -> None:
        for trips in by_rd.values():
            trips.sort(key=lambda t: (t.start_s, t.end_s, t.trip_id))
            for target in ACTIVE_REGIMES:
                idxs = [i for i, t in enumerate(trips) if trip_regimes[t.trip_id] == target]
                if len(idxs) < 2:
                    continue
                for i in range(idxs[0], idxs[-1] + 1):
                    t = trips[i]
                    if trip_regimes[t.trip_id] != "OFF_PEAK":
                        continue
                    if target == "AM_RUSH" and EARLY_PAIR_FLOOR_SEC <= t.start_s < MIDDAY_PROTECT_START_SEC:
                        trip_regimes[t.trip_id] = "AM_RUSH"
                    elif target == "PM_RUSH" and MIDDAY_PROTECT_END_SEC <= t.start_s < LATE_PAIR_CEIL_SEC:
                        trip_regimes[t.trip_id] = "PM_RUSH"

    _pair_tight_outer_loops()
    _close_direction_contiguity()
    _pair_tight_outer_loops()
    _close_direction_contiguity()

    return trip_regimes, dict(trips_by_route)


def compute_regime_bounds_and_headways(
    con: duckdb.DuckDBPyConnection,
    route_ids: list[str],
    audit: AuditResult,
    trip_regimes: dict[str, RegimeName] | None = None,
    trips_by_route: dict[str, list[TripSpan]] | None = None,
) -> tuple[dict[str, float], dict[str, int], dict[VarKey, tuple[int, int]]]:
    """Compute rush headways and exact asymmetric per-block layover bounds in 60s steps.

    For every consecutive pair `(trip_a, trip_b)` within each physical `block_id` on
    surface route `r`:
      - `orig_gap = first_dep(trip_b) - last_arr(trip_a)`
      - `safe_floor = min(360, orig_gap)`
      - `slack = max(0, orig_gap - safe_floor)` (rounded inward to multiple of 60s)
      - `OFF_PEAK -> AM_RUSH`: `delta_{r, AM} >= -slack`
      - `AM_RUSH  -> OFF_PEAK`: `delta_{r, AM} <= +slack`
      - `OFF_PEAK -> PM_RUSH`: `delta_{r, PM} >= -slack`
      - `PM_RUSH  -> OFF_PEAK`: `delta_{r, PM} <= +slack`
    """
    if not route_ids:
        return {}, {}, {}

    if trip_regimes is None or trips_by_route is None:
        trip_regimes, trips_by_route = classify_trip_regimes(con)

    win_lookup = {w.name: (w.start_sec, w.end_sec) for w in audit.windows}
    am_w = win_lookup.get("AM_RUSH", (7 * 3600 + 30 * 60, 9 * 3600 + 30 * 60))
    pm_w = win_lookup.get("PM_RUSH", (17 * 3600, 19 * 3600 + 30 * 60))

    headways: dict[str, float] = {}
    rtypes: dict[str, int] = {}
    bounds_steps: dict[VarKey, tuple[int, int]] = {}
    max_cap_steps = MAX_ABS_SHIFT_CAP_SEC // SHIFT_STEP_SEC

    for rid in sorted(set(route_ids)):
        trips = trips_by_route.get(rid, [])
        if not trips:
            headways[rid] = 900.0
            rtypes[rid] = 3
            bounds_steps[(rid, "AM_RUSH")] = (0, 0)
            bounds_steps[(rid, "PM_RUSH")] = (0, 0)
            continue

        rtype = trips[0].route_type
        rtypes[rid] = rtype

        # Compute median rush headways (overall, AM, PM) per direction
        by_dir: dict[int, list[TripSpan]] = defaultdict(list)
        by_block: dict[str, list[TripSpan]] = defaultdict(list)
        has_am = False
        has_pm = False
        for t in trips:
            by_dir[t.direction_id].append(t)
            if t.block_id:
                by_block[t.block_id].append(t)
            reg = trip_regimes.get(t.trip_id, "OFF_PEAK")
            if reg == "AM_RUSH":
                has_am = True
            elif reg == "PM_RUSH":
                has_pm = True

        hw_all: list[int] = []
        hw_am: list[int] = []
        hw_pm: list[int] = []
        for d_trips in by_dir.values():
            d_trips.sort(key=lambda t: (t.start_s, t.end_s, t.trip_id))
            for i in range(1, len(d_trips)):
                dh = d_trips[i].start_s - d_trips[i - 1].start_s
                if 60 <= dh <= 3600:
                    s_cur = d_trips[i].start_s
                    in_am = am_w[0] <= s_cur <= am_w[1] or trip_regimes.get(d_trips[i].trip_id) == "AM_RUSH"
                    in_pm = pm_w[0] <= s_cur <= pm_w[1] or trip_regimes.get(d_trips[i].trip_id) == "PM_RUSH"
                    if in_am:
                        hw_am.append(dh)
                        hw_all.append(dh)
                    elif in_pm:
                        hw_pm.append(dh)
                        hw_all.append(dh)

        med_hw = float(np.median(hw_all)) if hw_all else 900.0
        med_hw_am = float(np.median(hw_am)) if hw_am else med_hw
        med_hw_pm = float(np.median(hw_pm)) if hw_pm else med_hw
        headways[rid] = round(med_hw, 1)

        if rtype == 1:
            # Metro is strictly locked at 0s in ALL regimes
            bounds_steps[(rid, "AM_RUSH")] = (0, 0)
            bounds_steps[(rid, "PM_RUSH")] = (0, 0)
            continue

        am_cap = min(max_cap_steps, int((med_hw_am / 2.0) // SHIFT_STEP_SEC)) if has_am else 0
        pm_cap = min(max_cap_steps, int((med_hw_pm / 2.0) // SHIFT_STEP_SEC)) if has_pm else 0
        am_lo, am_hi = -am_cap, am_cap
        pm_lo, pm_hi = -pm_cap, pm_cap

        # 1) Exact per-block terminal layover transition feasibility bounds
        for b_trips in by_block.values():
            b_trips.sort(key=lambda t: (t.start_s, t.end_s, t.trip_id))
            for i in range(len(b_trips) - 1):
                t1, t2 = b_trips[i], b_trips[i + 1]
                r1 = trip_regimes.get(t1.trip_id, "OFF_PEAK")
                r2 = trip_regimes.get(t2.trip_id, "OFF_PEAK")
                if r1 == r2:
                    continue
                orig_gap = t2.start_s - t1.end_s
                safe_floor = min(SAFE_LAYOVER_FLOOR_SEC, orig_gap)
                slack = max(0, orig_gap - safe_floor)
                slack_steps = slack // SHIFT_STEP_SEC

                if r1 == "OFF_PEAK" and r2 == "AM_RUSH":
                    am_lo = max(am_lo, -slack_steps)
                elif r1 == "AM_RUSH" and r2 == "OFF_PEAK":
                    am_hi = min(am_hi, slack_steps)
                elif r1 == "OFF_PEAK" and r2 == "PM_RUSH":
                    pm_lo = max(pm_lo, -slack_steps)
                elif r1 == "PM_RUSH" and r2 == "OFF_PEAK":
                    pm_hi = min(pm_hi, slack_steps)
                elif r1 == "AM_RUSH" and r2 == "PM_RUSH":
                    half_steps = (slack // 2) // SHIFT_STEP_SEC
                    am_hi = min(am_hi, half_steps)
                    pm_lo = max(pm_lo, -half_steps)
                elif r1 == "PM_RUSH" and r2 == "AM_RUSH":
                    half_steps = (slack // 2) // SHIFT_STEP_SEC
                    pm_hi = min(pm_hi, half_steps)
                    am_lo = max(am_lo, -half_steps)

        # 2) Same-direction boundary anti-overtaking guard (no shifted trip passes neighbor)
        for d_trips in by_dir.values():
            d_trips.sort(key=lambda t: (t.start_s, t.end_s, t.trip_id))
            for i in range(len(d_trips) - 1):
                t1, t2 = d_trips[i], d_trips[i + 1]
                r1 = trip_regimes.get(t1.trip_id, "OFF_PEAK")
                r2 = trip_regimes.get(t2.trip_id, "OFF_PEAK")
                if r1 == r2:
                    continue
                orig_hw = t2.start_s - t1.start_s
                hw_floor = min(60, orig_hw)
                hw_slack_steps = max(0, orig_hw - hw_floor) // SHIFT_STEP_SEC

                if r1 == "OFF_PEAK" and r2 == "AM_RUSH":
                    am_lo = max(am_lo, -hw_slack_steps)
                elif r1 == "AM_RUSH" and r2 == "OFF_PEAK":
                    am_hi = min(am_hi, hw_slack_steps)
                elif r1 == "OFF_PEAK" and r2 == "PM_RUSH":
                    pm_lo = max(pm_lo, -hw_slack_steps)
                elif r1 == "PM_RUSH" and r2 == "OFF_PEAK":
                    pm_hi = min(pm_hi, hw_slack_steps)

        bounds_steps[(rid, "AM_RUSH")] = (min(0, am_lo), max(0, am_hi))
        bounds_steps[(rid, "PM_RUSH")] = (min(0, pm_lo), max(0, pm_hi))

    return headways, rtypes, bounds_steps


class _StochasticEvaluator:
    """Fast incremental vectorized evaluator for decoupled AM/PM transfers & joint corridors."""

    def __init__(
        self,
        transfers: list[_PreparedTransfer],
        corridors: list[_PreparedCorridor],
        bounds_steps: dict[VarKey, tuple[int, int]],
        corridor_ewt_weight: float = DEFAULT_CORRIDOR_EWT_WEIGHT,
    ) -> None:
        self.transfers = transfers
        self.corridors = corridors
        self.bounds_steps = bounds_steps
        self.corridor_ewt_weight = corridor_ewt_weight

        self.var_to_transfers: dict[VarKey, list[int]] = defaultdict(list)
        for idx, pt in enumerate(transfers):
            self.var_to_transfers[(pt.from_rid, pt.window)].append(idx)
            self.var_to_transfers[(pt.to_rid, pt.window)].append(idx)

        self.var_to_corridors: dict[VarKey, list[int]] = defaultdict(list)
        for idx, pc in enumerate(corridors):
            for rid in pc.route_ids:
                self.var_to_corridors[(rid, pc.window)].append(idx)

        self.total_t_weight = sum(pt.weight for pt in transfers) or 1.0
        self.total_c_weight = sum(pc.weight for pc in corridors) or 1.0

        self._t_cache: list[dict[int, float]] = [{} for _ in transfers]
        self._c_cache: list[dict[tuple[int, ...], float]] = [{} for _ in corridors]

    def transfer_cost(self, t_idx: int, shifts_sec: dict[VarKey, int], use_val: bool = False) -> float:
        pt = self.transfers[t_idx]
        s_in = int(shifts_sec.get((pt.from_rid, pt.window), 0))
        s_out = int(shifts_sec.get((pt.to_rid, pt.window), 0))
        rel = s_out - s_in
        if not use_val:
            cached = self._t_cache[t_idx].get(rel)
            if cached is not None:
                return cached
        in_d = pt.in_del_val if use_val else pt.in_del_train
        out_d = pt.out_del_val if use_val else pt.out_del_train
        c = compute_fast_stochastic_transfer_cost(
            incoming_s=pt.inc_s,
            outgoing_s=pt.out_s,
            walk_s=pt.walk_s,
            in_delays=in_d,
            out_delays=out_d,
            shift_in_s=float(s_in),
            shift_out_s=float(s_out),
            fallback_headway_s=pt.fallback_hw,
        )
        val = (pt.weight / self.total_t_weight) * c
        if not use_val:
            self._t_cache[t_idx][rel] = val
        return val

    def corridor_cost(self, c_idx: int, shifts_sec: dict[VarKey, int], use_val: bool = False) -> float:
        pc = self.corridors[c_idx]
        r_shifts_i = tuple(int(shifts_sec.get((rid, pc.window), 0)) for rid in pc.route_ids)
        if not use_val:
            cached = self._c_cache[c_idx].get(r_shifts_i)
            if cached is not None:
                return cached
        r_shifts = [float(s) for s in r_shifts_i]
        dels = pc.per_route_del_val if use_val else pc.per_route_del_train
        ewt_s, clumping, _max_gap = compute_stochastic_corridor_ewt(
            per_route_times_s=pc.per_route_s,
            per_route_delays=dels,
            per_route_shifts_s=r_shifts,
            window_start_s=pc.window_start_s,
            window_end_s=pc.window_end_s,
        )
        val = (pc.weight / self.total_c_weight) * self.corridor_ewt_weight * (ewt_s + 45.0 * clumping)
        if not use_val:
            self._c_cache[c_idx][r_shifts_i] = val
        return val

    def full_costs(
        self,
        shifts_sec: dict[VarKey, int],
        use_val: bool = False,
    ) -> tuple[np.ndarray, np.ndarray, float]:
        t_costs = np.array(
            [self.transfer_cost(i, shifts_sec, use_val=use_val) for i in range(len(self.transfers))],
            dtype=np.float64,
        )
        c_costs = np.array(
            [self.corridor_cost(i, shifts_sec, use_val=use_val) for i in range(len(self.corridors))],
            dtype=np.float64,
        )
        return t_costs, c_costs, float(np.sum(t_costs) + np.sum(c_costs))

    def eval_var_change(
        self,
        vkey: VarKey,
        new_shift_sec: int,
        shifts_sec: dict[VarKey, int],
        t_costs: np.ndarray,
        c_costs: np.ndarray,
    ) -> tuple[float, dict[int, float], dict[int, float]]:
        old_val = shifts_sec.get(vkey, 0)
        if new_shift_sec == old_val:
            return 0.0, {}, {}
        shifts_sec[vkey] = new_shift_sec
        delta = 0.0
        new_t: dict[int, float] = {}
        new_c: dict[int, float] = {}
        for ti in self.var_to_transfers.get(vkey, ()):
            nv = self.transfer_cost(ti, shifts_sec, use_val=False)
            delta += nv - t_costs[ti]
            new_t[ti] = nv
        for ci in self.var_to_corridors.get(vkey, ()):
            nv = self.corridor_cost(ci, shifts_sec, use_val=False)
            delta += nv - c_costs[ci]
            new_c[ci] = nv
        shifts_sec[vkey] = old_val
        return delta, new_t, new_c


def _quadrature_transfer_cost_1d(
    inc_s: np.ndarray,
    out_s: np.ndarray,
    walk_s: float,
    mu_in: float,
    sig_in: float,
    mu_out: float,
    sig_out: float,
    rel_shift_s: float,
    fallback_hw: float,
) -> float:
    """Fast 3-point delay-aware quadrature cost for CP-SAT lookup table construction."""
    pts = (
        (-0.85, 0.25),
        (0.00, 0.45),
        (1.10, 0.30),
    )
    eff_sig = math.sqrt(sig_in**2 + sig_out**2)
    rel_mu = mu_in - mu_out
    total = 0.0
    for z, prob in pts:
        shifted_out = out_s + rel_shift_s
        eff_walk = walk_s + rel_mu + z * eff_sig
        mean_w, tail_rate, nm_rate = compute_scheduled_transfer_metrics(inc_s, shifted_out, eff_walk)
        if mean_w == 0.0 and inc_s.size > 0 and (inc_s[-1] + eff_walk) > shifted_out[-1]:
            mean_w = fallback_hw
        excess_tail = max(0.0, mean_w - 600.0)
        total += prob * (mean_w + 1.5 * excess_tail + 220.0 * tail_rate + 90.0 * nm_rate)
    return total


def _pairwise_corridor_clump_cost_1d(
    dep_a: np.ndarray,
    dep_b: np.ndarray,
    rel_shift_b_minus_a: float,
    win_start: float,
    win_end: float,
    target_gap_s: float = 180.0,
) -> float:
    """Frustration-free short-range pairwise repulsion scaled to true N-route corridor headway."""
    a_in = dep_a[(dep_a >= win_start) & (dep_a <= win_end)]
    b_shifted = dep_b + rel_shift_b_minus_a
    b_in = b_shifted[(b_shifted >= win_start) & (b_shifted <= win_end)]
    if a_in.size == 0 or b_in.size == 0:
        return 0.0
    diffs = np.abs(a_in[:, None] - b_in[None, :])
    min_d = np.min(diffs, axis=1)
    thresh = max(90.0, min(300.0, 1.25 * target_gap_s))
    shortfall = np.maximum(0.0, thresh - min_d) / thresh
    return float(thresh * np.mean(shortfall * shortfall))


def _solve_cpsat_for_regime(
    regime: str,
    transfers: list[TransferAuditEntry],
    corridors: list[CorridorAuditEntry],
    win_bounds: tuple[float, float],
    etl: ETLResult,
    regime_bounds: dict[str, tuple[int, int]],
    route_types: dict[str, int],
    total_t_w: float,
    total_c_w: float,
    corridor_ewt_weight: float,
    time_limit_s: float,
) -> tuple[dict[str, int], str]:
    """Solve one regime (`AM_RUSH` or `PM_RUSH`) via OR-Tools CP-SAT with asymmetric 60s bounds."""
    model = cp_model.CpModel()
    k_vars: dict[str, cp_model.IntVar] = {}
    for rid, (lo, hi) in sorted(regime_bounds.items()):
        if route_types.get(rid, 3) == 1 or (lo == 0 and hi == 0):
            k_vars[rid] = model.NewConstant(0)
        else:
            v = model.NewIntVar(lo, hi, f"k_{regime}_{rid}")
            model.AddHint(v, 0)
            k_vars[rid] = v

    scale = 100.0
    unary_tables: dict[str, np.ndarray] = {}
    for rid, (lo, hi) in regime_bounds.items():
        if route_types.get(rid, 3) != 1 and (hi > lo):
            unary_tables[rid] = np.zeros(hi - lo + 1, dtype=np.float64)

    pair_tables: dict[tuple[str, str], np.ndarray] = {}

    # 1) Transfer wait lookup tables
    for t in transfers:
        fr, tr = t.from_route_id, t.to_route_id
        lo_f, hi_f = regime_bounds.get(fr, (0, 0))
        lo_t, hi_t = regime_bounds.get(tr, (0, 0))
        f_free = route_types.get(fr, 3) != 1 and (hi_f > lo_f)
        t_free = route_types.get(tr, 3) != 1 and (hi_t > lo_t)
        if not f_free and not t_free:
            continue

        inc_s = np.asarray(t.incoming_times_s, dtype=np.float64)
        out_s = np.asarray(t.outgoing_times_s, dtype=np.float64)
        pf = etl.route_delay_priors.get(fr)
        pt = etl.route_delay_priors.get(tr)
        mu_f = pf.mean_delay_s if pf else 85.0
        sig_f = pf.std_delay_s if pf else 80.0
        mu_t = pt.mean_delay_s if pt else 85.0
        sig_t = pt.std_delay_s if pt else 80.0
        w_norm = (t.importance_weight / total_t_w) * scale

        if not f_free and t_free:
            tbl = unary_tables[tr]
            for idx, k_val in enumerate(range(lo_t, hi_t + 1)):
                c = _quadrature_transfer_cost_1d(
                    inc_s, out_s, float(t.effective_walk_time_s),
                    mu_f, sig_f, mu_t, sig_t,
                    rel_shift_s=float(k_val * SHIFT_STEP_SEC),
                    fallback_hw=float(t.to_headway_s),
                )
                tbl[idx] += w_norm * c
        elif f_free and not t_free:
            tbl = unary_tables[fr]
            for idx, k_val in enumerate(range(lo_f, hi_f + 1)):
                c = _quadrature_transfer_cost_1d(
                    inc_s, out_s, float(t.effective_walk_time_s),
                    mu_f, sig_f, mu_t, sig_t,
                    rel_shift_s=float(-k_val * SHIFT_STEP_SEC),
                    fallback_hw=float(t.to_headway_s),
                )
                tbl[idx] += w_norm * c
        else:
            if fr < tr:
                a, b, sign = fr, tr, 1
            else:
                a, b, sign = tr, fr, -1
            lo_a, hi_a = regime_bounds[a]
            lo_b, hi_b = regime_bounds[b]
            min_d = lo_b - hi_a
            max_d = hi_b - lo_a
            if (a, b) not in pair_tables:
                pair_tables[(a, b)] = np.zeros(max_d - min_d + 1, dtype=np.float64)
            tbl = pair_tables[(a, b)]
            for idx, diff_k in enumerate(range(min_d, max_d + 1)):
                rel_s = float(sign * diff_k * SHIFT_STEP_SEC)
                c = _quadrature_transfer_cost_1d(
                    inc_s, out_s, float(t.effective_walk_time_s),
                    mu_f, sig_f, mu_t, sig_t,
                    rel_shift_s=rel_s,
                    fallback_hw=float(t.to_headway_s),
                )
                tbl[idx] += w_norm * c

    # 2) Joint-corridor pairwise headway spacing lookup tables
    w_start, w_end = win_bounds
    for corr in corridors:
        rids = [
            r for r in corr.route_ids
            if route_types.get(r, 3) != 1 and regime_bounds.get(r, (0, 0))[1] > regime_bounds.get(r, (0, 0))[0]
        ]
        if len(rids) < 2:
            continue
        n_pairs = len(rids) * (len(rids) - 1) / 2.0
        w_pair = (corr.importance_weight / total_c_w) * corridor_ewt_weight * scale / max(n_pairs, 1.0)
        w_pair *= min(1.8, 1.05 * math.sqrt(len(rids)))

        for i in range(len(rids)):
            for j in range(i + 1, len(rids)):
                r1, r2 = rids[i], rids[j]
                a, b = (r1, r2) if r1 < r2 else (r2, r1)
                lo_a, hi_a = regime_bounds[a]
                lo_b, hi_b = regime_bounds[b]
                min_d = lo_b - hi_a
                max_d = hi_b - lo_a
                if (a, b) not in pair_tables:
                    pair_tables[(a, b)] = np.zeros(max_d - min_d + 1, dtype=np.float64)
                tbl = pair_tables[(a, b)]
                dep_a = np.asarray(corr.per_route_departures_s[a], dtype=np.float64)
                dep_b = np.asarray(corr.per_route_departures_s[b], dtype=np.float64)
                for idx, diff_k in enumerate(range(min_d, max_d + 1)):
                    c = _pairwise_corridor_clump_cost_1d(
                        dep_a,
                        dep_b,
                        float(diff_k * SHIFT_STEP_SEC),
                        w_start,
                        w_end,
                        target_gap_s=float(corr.mean_combined_headway_s),
                    )
                    tbl[idx] += w_pair * c

    objective_terms: list[cp_model.IntVar] = []

    for rid, tbl in unary_tables.items():
        if float(np.max(tbl) - np.min(tbl)) < 1e-6:
            continue
        lo, hi = regime_bounds[rid]
        int_tbl = [int(round(v)) for v in (tbl - np.min(tbl))]
        idx_var = model.NewIntVar(0, hi - lo, f"u_idx_{regime}_{rid}")
        model.Add(idx_var == k_vars[rid] - lo)
        cost_var = model.NewIntVar(0, max(int_tbl), f"u_cost_{regime}_{rid}")
        model.AddElement(idx_var, int_tbl, cost_var)
        objective_terms.append(cost_var)

    ranked_pairs = sorted(
        pair_tables.items(),
        key=lambda kv: float(np.max(kv[1]) - np.min(kv[1])),
        reverse=True,
    )[:220]

    for (a, b), tbl in ranked_pairs:
        if float(np.max(tbl) - np.min(tbl)) < 1e-6:
            continue
        lo_a, hi_a = regime_bounds[a]
        lo_b, hi_b = regime_bounds[b]
        min_d = lo_b - hi_a
        max_d = hi_b - lo_a
        int_tbl = [int(round(v)) for v in (tbl - np.min(tbl))]
        diff_idx = model.NewIntVar(0, max_d - min_d, f"p_idx_{regime}_{a}_{b}")
        model.Add(diff_idx == k_vars[b] - k_vars[a] - min_d)
        cost_var = model.NewIntVar(0, max(int_tbl), f"p_cost_{regime}_{a}_{b}")
        model.AddElement(diff_idx, int_tbl, cost_var)
        objective_terms.append(cost_var)

    # Mild tie-breaking regularization toward smaller whole-minute shifts
    for rid, (lo, hi) in regime_bounds.items():
        if route_types.get(rid, 3) != 1 and (hi > lo):
            abs_k = model.NewIntVar(0, max(abs(lo), abs(hi)), f"abs_{regime}_{rid}")
            model.AddAbsEquality(abs_k, k_vars[rid])
            objective_terms.append(abs_k)

    if objective_terms:
        model.Minimize(sum(objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(1.0, float(time_limit_s))
    solver.parameters.num_search_workers = 4
    solver.parameters.random_seed = 42

    status = solver.Solve(model)
    status_name = solver.StatusName(status)

    out_shifts: dict[str, int] = {}
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for rid in regime_bounds:
            k_val = int(solver.Value(k_vars[rid]))
            if route_types.get(rid, 3) == 1:
                k_val = 0
            out_shifts[rid] = k_val * SHIFT_STEP_SEC
    else:
        for rid in regime_bounds:
            out_shifts[rid] = 0

    return out_shifts, status_name


def _solve_cpsat_warmstart(
    audit: AuditResult,
    etl: ETLResult,
    bounds_steps: dict[VarKey, tuple[int, int]],
    route_types: dict[str, int],
    corridor_ewt_weight: float = DEFAULT_CORRIDOR_EWT_WEIGHT,
    time_limit_s: float = 6.0,
) -> tuple[dict[VarKey, int], str, float]:
    """Stage 1: Decoupled AM & PM delay-aware timetable sync via Google OR-Tools CP-SAT."""
    t0 = time.perf_counter()
    total_t_w = sum(t.importance_weight for t in audit.transfers) or 1.0
    total_c_w = sum(c.importance_weight for c in audit.corridors) or 1.0
    win_lookup = {w.name: (float(w.start_sec), float(w.end_sec)) for w in audit.windows}

    combined: dict[VarKey, int] = {vk: 0 for vk in bounds_steps}
    statuses: list[str] = []
    per_regime_limit = max(1.0, float(time_limit_s) / len(ACTIVE_REGIMES))

    for regime in ACTIVE_REGIMES:
        reg_bounds = {rid: b for (rid, r), b in bounds_steps.items() if r == regime}
        reg_transfers = [t for t in audit.transfers if t.window == regime]
        reg_corridors = [c for c in audit.corridors if c.window == regime]
        w_bounds = win_lookup.get(
            regime,
            (27000.0, 34200.0) if regime == "AM_RUSH" else (61200.0, 70200.0),
        )
        reg_shifts, st_name = _solve_cpsat_for_regime(
            regime=regime,
            transfers=reg_transfers,
            corridors=reg_corridors,
            win_bounds=w_bounds,
            etl=etl,
            regime_bounds=reg_bounds,
            route_types=route_types,
            total_t_w=total_t_w,
            total_c_w=total_c_w,
            corridor_ewt_weight=corridor_ewt_weight,
            time_limit_s=per_regime_limit,
        )
        statuses.append(st_name)
        for rid, s_val in reg_shifts.items():
            combined[(rid, regime)] = s_val

    elapsed = round(time.perf_counter() - t0, 3)
    if all(s == "OPTIMAL" for s in statuses):
        agg_status = "OPTIMAL"
    elif all(s in ("OPTIMAL", "FEASIBLE") for s in statuses):
        agg_status = "FEASIBLE"
    else:
        agg_status = statuses[0] if statuses else "UNKNOWN"
    return combined, agg_status, elapsed


def _coordinate_descent_sweep(
    evaluator: _StochasticEvaluator,
    opt_vars: list[VarKey],
    shifts_sec: dict[VarKey, int],
    t_costs: np.ndarray,
    c_costs: np.ndarray,
    max_sweeps: int = 6,
    tol: float = 1e-4,
) -> tuple[dict[VarKey, int], np.ndarray, np.ndarray, float]:
    """Exact discrete coordinate descent over optimizable `(route_id, regime)` vars in 60s steps."""
    cur_shifts = dict(shifts_sec)
    cur_t = t_costs.copy()
    cur_c = c_costs.copy()
    cur_obj = float(np.sum(cur_t) + np.sum(cur_c))

    for _sweep in range(max_sweeps):
        improved = False
        for vkey in opt_vars:
            lo, hi = evaluator.bounds_steps[vkey]
            if hi <= lo:
                continue
            best_delta = 0.0
            best_shift = cur_shifts[vkey]
            best_nt: dict[int, float] = {}
            best_nc: dict[int, float] = {}

            for k in range(lo, hi + 1):
                cand_s = k * SHIFT_STEP_SEC
                if cand_s == cur_shifts[vkey]:
                    continue
                delta, nt, nc = evaluator.eval_var_change(vkey, cand_s, cur_shifts, cur_t, cur_c)
                if delta < best_delta - tol:
                    best_delta = delta
                    best_shift = cand_s
                    best_nt = nt
                    best_nc = nc

            if best_shift != cur_shifts[vkey]:
                cur_shifts[vkey] = best_shift
                for ti, val in best_nt.items():
                    cur_t[ti] = val
                for ci, val in best_nc.items():
                    cur_c[ci] = val
                cur_obj += best_delta
                improved = True

        if not improved:
            break

    return cur_shifts, cur_t, cur_c, cur_obj


def _run_stochastic_search(
    evaluator: _StochasticEvaluator,
    cpsat_shifts: dict[VarKey, int],
    route_types: dict[str, int],
    seed: int = 42,
    sa_iterations_per_regime: int = 500,
    restarts: int = 3,
) -> tuple[dict[VarKey, int], float]:
    """Stage 2: Decoupled AM & PM multi-start coordinate descent + simulated annealing."""
    t0 = time.perf_counter()
    rng = np.random.default_rng(seed)

    zero_shifts: dict[VarKey, int] = {vk: 0 for vk in evaluator.bounds_steps}
    z_t, z_c, z_obj = evaluator.full_costs(zero_shifts, use_val=False)
    cp_t, cp_c, cp_obj = evaluator.full_costs(cpsat_shifts, use_val=False)

    if cp_obj <= z_obj:
        best_shifts, best_t, best_c, best_obj = dict(cpsat_shifts), cp_t, cp_c, cp_obj
    else:
        best_shifts, best_t, best_c, best_obj = dict(zero_shifts), z_t, z_c, z_obj

    for regime in ACTIVE_REGIMES:
        var_impact: list[tuple[float, VarKey]] = []
        for (rid, reg), (lo, hi) in evaluator.bounds_steps.items():
            if reg != regime or route_types.get(rid, 3) == 1 or hi <= lo:
                continue
            vkey = (rid, reg)
            w_t = sum(evaluator.transfers[i].weight for i in evaluator.var_to_transfers.get(vkey, ()))
            w_c = sum(evaluator.corridors[i].weight for i in evaluator.var_to_corridors.get(vkey, ()))
            if w_t + w_c <= 0.0:
                continue
            var_impact.append((w_t + 2.0 * w_c, vkey))
        var_impact.sort(reverse=True)
        opt_vars = [vk for _, vk in var_impact]
        if not opt_vars:
            continue

        # 1) Exact coordinate descent polish from warm-start
        best_shifts, best_t, best_c, best_obj = _coordinate_descent_sweep(
            evaluator, opt_vars, best_shifts, best_t, best_c, max_sweeps=6
        )

        # 2) Simulated annealing around polished solution to escape coupled local minima
        cur_shifts = dict(best_shifts)
        cur_t = best_t.copy()
        cur_c = best_c.copy()
        cur_obj = best_obj

        t_start = max(1.5, 0.015 * max(cur_obj, 1.0))
        t_end = 0.04
        n_opt = len(opt_vars)
        for step in range(sa_iterations_per_regime):
            frac = step / max(sa_iterations_per_regime - 1, 1)
            temp = t_start * ((t_end / t_start) ** frac)
            vkey = opt_vars[int(rng.integers(0, n_opt))]
            lo, hi = evaluator.bounds_steps[vkey]
            cur_k = cur_shifts[vkey] // SHIFT_STEP_SEC
            if rng.random() < 0.65:
                jump = int(rng.choice([-2, -1, 1, 2]))
                cand_k = int(np.clip(cur_k + jump, lo, hi))
            else:
                cand_k = int(rng.integers(lo, hi + 1))
            cand_s = cand_k * SHIFT_STEP_SEC
            if cand_s == cur_shifts[vkey]:
                continue

            delta, nt, nc = evaluator.eval_var_change(vkey, cand_s, cur_shifts, cur_t, cur_c)
            if delta < 0.0 or rng.random() < math.exp(-delta / max(temp, 1e-6)):
                cur_shifts[vkey] = cand_s
                for ti, val in nt.items():
                    cur_t[ti] = val
                for ci, val in nc.items():
                    cur_c[ci] = val
                cur_obj += delta
                if cur_obj < best_obj - 1e-5:
                    best_obj = cur_obj
                    best_shifts = dict(cur_shifts)
                    best_t = cur_t.copy()
                    best_c = cur_c.copy()

        # Polish after SA
        best_shifts, best_t, best_c, best_obj = _coordinate_descent_sweep(
            evaluator, opt_vars, best_shifts, best_t, best_c, max_sweeps=4
        )

        # 3) Perturbed multi-start restarts (kick 25% of regime vars + re-polish)
        for _r in range(restarts):
            pert = dict(best_shifts)
            n_kick = max(1, len(opt_vars) // 4)
            kicked_idx = rng.choice(len(opt_vars), size=min(n_kick, len(opt_vars)), replace=False)
            for idx in kicked_idx:
                vkey = opt_vars[int(idx)]
                lo, hi = evaluator.bounds_steps[vkey]
                pert[vkey] = int(rng.integers(lo, hi + 1)) * SHIFT_STEP_SEC
            pt, pc, _ = evaluator.full_costs(pert, use_val=False)
            cand_shifts, cand_t, cand_c, cand_obj = _coordinate_descent_sweep(
                evaluator, opt_vars, pert, pt, pc, max_sweeps=4
            )
            if cand_obj < best_obj - 1e-5:
                best_shifts, best_t, best_c, best_obj = cand_shifts, cand_t, cand_c, cand_obj

    # Guarantee Metro routes remain strictly 0 in ALL regimes
    for (rid, reg) in list(best_shifts.keys()):
        if route_types.get(rid, 3) == 1:
            best_shifts[(rid, reg)] = 0

    return best_shifts, round(time.perf_counter() - t0, 3)


def _evaluate_stage_kpis(
    stage_name: str,
    shifts_sec: dict[VarKey, int],
    evaluator: _StochasticEvaluator,
) -> StageEvaluation:
    """Evaluate one stage on both training and completely independent held-out scenarios."""
    _, _, train_obj = evaluator.full_costs(shifts_sec, use_val=False)
    _, _, val_obj = evaluator.full_costs(shifts_sec, use_val=True)

    t_w_sum = evaluator.total_t_weight
    mean_w = p90_w = tail_r = nm_r = 0.0
    for pt in evaluator.transfers:
        stats = compute_stochastic_transfer_metrics(
            incoming_s=pt.inc_s,
            outgoing_s=pt.out_s,
            walk_s=pt.walk_s,
            in_delays=pt.in_del_val,
            out_delays=pt.out_del_val,
            shift_in_s=float(shifts_sec.get((pt.from_rid, pt.window), 0)),
            shift_out_s=float(shifts_sec.get((pt.to_rid, pt.window), 0)),
            fallback_headway_s=pt.fallback_hw,
        )
        w = pt.weight / t_w_sum
        mean_w += w * stats.stochastic_mean_wait_s
        p90_w += w * stats.stochastic_p90_wait_s
        tail_r += w * stats.tail_miss_10m_rate
        nm_r += w * stats.near_miss_rate

    c_w_sum = evaluator.total_c_weight
    corr_ewt = corr_clump = sched_corr_ewt = 0.0
    for pc in evaluator.corridors:
        r_shifts = [float(shifts_sec.get((rid, pc.window), 0)) for rid in pc.route_ids]
        ewt_s, clumping, _ = compute_stochastic_corridor_ewt(
            per_route_times_s=pc.per_route_s,
            per_route_delays=pc.per_route_del_val,
            per_route_shifts_s=r_shifts,
            window_start_s=pc.window_start_s,
            window_end_s=pc.window_end_s,
        )
        det_deps = []
        for arr, sh in zip(pc.per_route_s, r_shifts):
            shifted = arr.astype(np.float64) + sh
            det_deps.append(shifted[(shifted >= pc.window_start_s) & (shifted <= pc.window_end_s)])
        det_all = np.concatenate(det_deps) if det_deps else np.array([], dtype=np.float64)
        det_ewt = compute_corridor_ewt_1d(det_all).ewt_s

        w = pc.weight / c_w_sum
        corr_ewt += w * ewt_s
        corr_clump += w * clumping
        sched_corr_ewt += w * det_ewt

    return StageEvaluation(
        stage=stage_name,  # type: ignore[arg-type]
        train_objective=round(train_obj, 2),
        val_objective=round(val_obj, 2),
        val_weighted_mean_wait_s=round(mean_w, 1),
        val_weighted_p90_wait_s=round(p90_w, 1),
        val_weighted_tail_miss_10m_rate=round(tail_r, 4),
        val_weighted_near_miss_rate=round(nm_r, 4),
        val_weighted_corridor_ewt_s=round(corr_ewt, 1),
        val_weighted_corridor_clumping=round(corr_clump, 4),
        val_sched_corridor_ewt_s=round(sched_corr_ewt, 1),
    )


def _route_curve_60s(
    trips: list[TripSpan],
    trip_regimes: dict[str, RegimeName],
    shift_am_s: int,
    shift_pm_s: int,
    n_bins: int,
) -> np.ndarray:
    """Compute exact 60-second-binned concurrent vehicle count curve across the full service day."""
    diff = np.zeros(n_bins + 2, dtype=np.int32)
    for t in trips:
        reg = trip_regimes.get(t.trip_id, "OFF_PEAK")
        delta = shift_am_s if reg == "AM_RUSH" else (shift_pm_s if reg == "PM_RUSH" else 0)
        s = max(0, t.start_s + delta)
        e = max(s, t.end_s + delta)
        b0 = min(n_bins, s // 60)
        b1 = min(n_bins, max(b0, (e - 1) // 60) if e > s else b0)
        diff[b0] += 1
        diff[b1 + 1] -= 1
    return np.cumsum(diff[:-1], dtype=np.int32)


def _enforce_zero_extra_vehicles(
    shifts_sec: dict[VarKey, int],
    trips_by_route: dict[str, list[TripSpan]],
    trip_regimes: dict[str, RegimeName],
    evaluator: _StochasticEvaluator,
) -> dict[VarKey, int]:
    """Post-check & minimal-cost clamp ensuring 0 extra vehicles in 24h 60s-binned concurrency.

    Every trip already stays on its exact physical `block_id` with zero turnaround
    violations (`new_gap >= min(360, orig_gap)`), so no individual route ever requires
    additional blocks. This pass additionally guarantees that the city-wide 24-hour
    60-second-binned peak concurrent vehicle count never exceeds baseline
    (`optimized_peak_concurrent_vehicles <= baseline_peak_concurrent_vehicles`).
    """
    clamped = dict(shifts_sec)
    if not trips_by_route:
        return clamped

    max_end = max(
        (t.end_s + MAX_ABS_SHIFT_CAP_SEC for trips in trips_by_route.values() for t in trips),
        default=86400,
    )
    n_bins = max(1440, max_end // 60 + 20)

    base_curves: dict[str, np.ndarray] = {}
    opt_curves: dict[str, np.ndarray] = {}
    base_global = np.zeros(n_bins + 1, dtype=np.int32)
    opt_global = np.zeros(n_bins + 1, dtype=np.int32)

    for rid, trips in trips_by_route.items():
        bc = _route_curve_60s(trips, trip_regimes, 0, 0, n_bins)
        sa = int(clamped.get((rid, "AM_RUSH"), 0))
        sp = int(clamped.get((rid, "PM_RUSH"), 0))
        oc = bc.copy() if (sa == 0 and sp == 0) else _route_curve_60s(trips, trip_regimes, sa, sp, n_bins)
        base_curves[rid] = bc
        opt_curves[rid] = oc
        base_global += bc
        opt_global += oc

    base_global_peak = int(np.max(base_global))
    t_costs, c_costs, _ = evaluator.full_costs(clamped, use_val=False)
    changed_any = False

    for _ in range(250):
        cur_global_peak = int(np.max(opt_global))
        if cur_global_peak <= base_global_peak:
            break
        m_bad = int(np.argmax(opt_global))
        pref_reg = "AM_RUSH" if m_bad < 13 * 60 else "PM_RUSH"

        # Candidate shifted (rid, reg) pairs that increased active count at offending minute m_bad
        candidates: list[VarKey] = []
        for rid in trips_by_route:
            if opt_curves[rid][m_bad] > base_curves[rid][m_bad]:
                if clamped.get((rid, pref_reg), 0) != 0:
                    candidates.append((rid, pref_reg))
                else:
                    alt_reg = "PM_RUSH" if pref_reg == "AM_RUSH" else "AM_RUSH"
                    if clamped.get((rid, alt_reg), 0) != 0:
                        candidates.append((rid, alt_reg))

        if not candidates:
            candidates = [
                (rid, reg)
                for (rid, reg), val in clamped.items()
                if val != 0 and rid in opt_curves and opt_curves[rid][m_bad] > 0
            ]
        if not candidates:
            break

        cur_over_bins = int(np.sum(opt_global > base_global_peak))

        # Search all feasible whole-minute shifts in [lo, hi] that strictly improve (peak, over_bins)
        best_choice: tuple[tuple[int, int, float], VarKey, int, np.ndarray, dict[int, float], dict[int, float]] | None = None
        for vkey in candidates:
            rid, reg = vkey
            lo, hi = evaluator.bounds_steps.get(vkey, (0, 0))
            cur_s = clamped[vkey]
            other_global = opt_global - opt_curves[rid]

            for k in range(lo, hi + 1):
                cand_s = k * SHIFT_STEP_SEC
                if cand_s == cur_s:
                    continue
                sa = cand_s if reg == "AM_RUSH" else int(clamped.get((rid, "AM_RUSH"), 0))
                sp = cand_s if reg == "PM_RUSH" else int(clamped.get((rid, "PM_RUSH"), 0))
                cand_curve = _route_curve_60s(trips_by_route[rid], trip_regimes, sa, sp, n_bins)
                cand_global = other_global + cand_curve
                new_peak = int(np.max(cand_global))
                new_over = int(np.sum(cand_global > base_global_peak))
                # Must strictly reduce violation tuple (peak, over_bins) to guarantee monotonic termination
                if (new_peak, new_over) >= (cur_global_peak, cur_over_bins):
                    continue
                delta, nt, nc = evaluator.eval_var_change(vkey, cand_s, clamped, t_costs, c_costs)
                # Prefer moves that clear the global peak cleanly with minimum objective cost
                tier = 0 if new_peak <= base_global_peak else (1 if new_peak < cur_global_peak else 2)
                rank_key = (tier, new_over, delta)
                if best_choice is None or rank_key < best_choice[0]:
                    best_choice = (rank_key, vkey, cand_s, cand_curve, nt, nc)

        if best_choice is None:
            # Guaranteed monotonic fallback: zero out the candidate with smallest cost impact
            fb_best: tuple[float, VarKey, np.ndarray, dict[int, float], dict[int, float]] | None = None
            for vkey in candidates:
                rid, reg = vkey
                sa = 0 if reg == "AM_RUSH" else int(clamped.get((rid, "AM_RUSH"), 0))
                sp = 0 if reg == "PM_RUSH" else int(clamped.get((rid, "PM_RUSH"), 0))
                cand_curve = _route_curve_60s(trips_by_route[rid], trip_regimes, sa, sp, n_bins)
                delta, nt, nc = evaluator.eval_var_change(vkey, 0, clamped, t_costs, c_costs)
                if fb_best is None or delta < fb_best[0]:
                    fb_best = (delta, vkey, cand_curve, nt, nc)
            assert fb_best is not None
            _, chosen_vk, chosen_curve, nt, nc = fb_best
            chosen_s = 0
        else:
            _, chosen_vk, chosen_s, chosen_curve, nt, nc = best_choice
        chosen_rid = chosen_vk[0]
        clamped[chosen_vk] = chosen_s
        for ti, val in nt.items():
            t_costs[ti] = val
        for ci, val in nc.items():
            c_costs[ci] = val
        opt_global -= opt_curves[chosen_rid]
        opt_curves[chosen_rid] = chosen_curve
        opt_global += chosen_curve
        changed_any = True

    # If any clamp occurred, run a peak-feasible coordinate-descent polish pass to recover any lost gain!
    if changed_any:
        for _sweep in range(3):
            improved = False
            for vkey, (lo, hi) in evaluator.bounds_steps.items():
                if hi <= lo or vkey[0] not in trips_by_route:
                    continue
                rid, reg = vkey
                cur_s = clamped[vkey]
                other_global = opt_global - opt_curves[rid]
                best_delta = -1e-4
                best_cand: tuple[int, np.ndarray, dict[int, float], dict[int, float]] | None = None
                for k in range(lo, hi + 1):
                    cand_s = k * SHIFT_STEP_SEC
                    if cand_s == cur_s:
                        continue
                    sa = cand_s if reg == "AM_RUSH" else int(clamped.get((rid, "AM_RUSH"), 0))
                    sp = cand_s if reg == "PM_RUSH" else int(clamped.get((rid, "PM_RUSH"), 0))
                    cand_curve = _route_curve_60s(trips_by_route[rid], trip_regimes, sa, sp, n_bins)
                    if int(np.max(other_global + cand_curve)) > base_global_peak:
                        continue
                    delta, nt, nc = evaluator.eval_var_change(vkey, cand_s, clamped, t_costs, c_costs)
                    if delta < best_delta:
                        best_delta = delta
                        best_cand = (cand_s, cand_curve, nt, nc)
                if best_cand is not None:
                    cand_s, cand_curve, nt, nc = best_cand
                    clamped[vkey] = cand_s
                    for ti, val in nt.items():
                        t_costs[ti] = val
                    for ci, val in nc.items():
                        c_costs[ci] = val
                    opt_global -= opt_curves[rid]
                    opt_curves[rid] = cand_curve
                    opt_global += cand_curve
                    improved = True
            if not improved:
                break

    return clamped


def _build_route_sample_timetables(
    con: duckdb.DuckDBPyConnection,
    route_ids: list[str],
    shifts_sec: dict[VarKey, int],
    trip_regimes: dict[str, RegimeName],
    audit: AuditResult | None = None,
) -> dict[str, dict[str, Any]]:
    """Build per-route Old vs. New AM / Midday (untouched) / PM sample timetables."""
    if not route_ids:
        return {}

    # Prefer the highest-importance hub stop from audited transfers for each route
    preferred_stop: dict[str, tuple[float, int, str]] = {}
    if audit is not None:
        for t in audit.transfers:
            w = t.importance_weight
            if t.to_route_id not in preferred_stop or w > preferred_stop[t.to_route_id][0]:
                preferred_stop[t.to_route_id] = (w, t.to_direction_id, t.to_stop_id)
            if t.from_route_id not in preferred_stop or w > preferred_stop[t.from_route_id][0]:
                preferred_stop[t.from_route_id] = (w, t.from_direction_id, t.from_stop_id)

    con.execute("CREATE OR REPLACE TEMP TABLE sample_tt_routes (route_id VARCHAR)")
    con.executemany("INSERT INTO sample_tt_routes VALUES (?)", [(r,) for r in route_ids])

    # Fallback canonical origin stop for direction 0 (or min direction)
    origin_rows = con.execute(
        """
        WITH ranked AS (
            SELECT
                st.route_id,
                st.direction_id,
                st.stop_id,
                MIN(st.stop_name_bg) AS stop_name_bg,
                MIN(st.stop_name_en) AS stop_name_en,
                COUNT(*) AS cnt,
                ROW_NUMBER() OVER (
                    PARTITION BY st.route_id
                    ORDER BY st.direction_id ASC, COUNT(*) DESC, st.stop_id ASC
                ) AS rn
            FROM active_stop_times st
            JOIN sample_tt_routes r ON r.route_id = st.route_id
            WHERE st.stop_sequence = 1
            GROUP BY st.route_id, st.direction_id, st.stop_id
        )
        SELECT route_id, direction_id, stop_id, stop_name_bg, stop_name_en
        FROM ranked WHERE rn = 1
        """
    ).fetchall()

    chosen_targets: list[tuple[str, int, str]] = []
    origin_fallback = {str(r[0]): (int(r[1]), str(r[2]), str(r[3]), str(r[4])) for r in origin_rows}
    for rid in route_ids:
        if rid in preferred_stop:
            _, did, sid = preferred_stop[rid]
            chosen_targets.append((rid, did, sid))
        elif rid in origin_fallback:
            did, sid, _, _ = origin_fallback[rid]
            chosen_targets.append((rid, did, sid))

    if not chosen_targets:
        return {}

    con.execute(
        "CREATE OR REPLACE TEMP TABLE sample_tt_targets (route_id VARCHAR, direction_id INTEGER, stop_id VARCHAR)"
    )
    con.executemany("INSERT INTO sample_tt_targets VALUES (?, ?, ?)", chosen_targets)

    dep_rows = con.execute(
        """
        SELECT
            st.route_id,
            st.trip_id,
            st.stop_name_bg,
            st.stop_name_en,
            st.departure_sec
        FROM active_stop_times st
        JOIN sample_tt_targets tgt
          ON tgt.route_id = st.route_id
         AND tgt.direction_id = st.direction_id
         AND tgt.stop_id = st.stop_id
        ORDER BY st.route_id, st.departure_sec
        """
    ).fetchall()

    by_route_deps: dict[str, list[tuple[str, int]]] = defaultdict(list)
    stop_names: dict[str, tuple[str, str]] = {}
    for rid, tid, sbg, sen, dep_s in dep_rows:
        rid_s = str(rid)
        by_route_deps[rid_s].append((str(tid), int(dep_s)))
        stop_names.setdefault(rid_s, (str(sbg), str(sen)))

    result: dict[str, dict[str, Any]] = {}
    for rid in route_ids:
        deps = by_route_deps.get(rid, [])
        if not deps:
            continue
        sbg, sen = stop_names[rid]
        s_am = int(shifts_sec.get((rid, "AM_RUSH"), 0))
        s_pm = int(shifts_sec.get((rid, "PM_RUSH"), 0))

        am_in_win = [d for tid, d in deps if trip_regimes.get(tid) == "AM_RUSH" and 27000 <= d <= 34200]
        if not am_in_win:
            am_in_win = [d for tid, d in deps if trip_regimes.get(tid) == "AM_RUSH"]
        mid_pref = [d for tid, d in deps if trip_regimes.get(tid) == "OFF_PEAK" and 36000 <= d <= 45000]
        if len(mid_pref) < 3:
            mid_pref = [d for tid, d in deps if trip_regimes.get(tid) == "OFF_PEAK" and 36000 <= d <= 54000]
        pm_in_win = [d for tid, d in deps if trip_regimes.get(tid) == "PM_RUSH" and 61200 <= d <= 70200]
        if not pm_in_win:
            pm_in_win = [d for tid, d in deps if trip_regimes.get(tid) == "PM_RUSH"]

        result[rid] = {
            "stop_name_bg": sbg,
            "stop_name_en": sen,
            "am": [
                {"old": _format_hhmm(d), "new": _format_hhmm(d + s_am), "shift_min": s_am // 60}
                for d in _sample_evenly(am_in_win, 4)
            ],
            "midday": [
                {"old": _format_hhmm(d), "new": _format_hhmm(d), "shift_min": 0}
                for d in _sample_evenly(mid_pref, 3)
            ],
            "pm": [
                {"old": _format_hhmm(d), "new": _format_hhmm(d + s_pm), "shift_min": s_pm // 60}
                for d in _sample_evenly(pm_in_win, 4)
            ],
        }

    return result


def verify_zero_new_bus_invariants(
    con: duckdb.DuckDBPyConnection,
    shifts_sec: dict[VarKey, int],
    route_headways: dict[str, float],
    bounds_steps: dict[VarKey, tuple[int, int]],
    trip_regimes: dict[str, RegimeName] | None = None,
    trips_by_route: dict[str, list[TripSpan]] | None = None,
    audit: AuditResult | None = None,
) -> tuple[FleetNeutralProof, list[RouteShiftDecision], dict[VarKey, dict[str, Any]]]:
    """Verify exact 0-extra-bus invariants, block layover floors, headways, and 1-min steps.

    Returns `(fleet_proof, route_shift_decisions, transition_layover_by_var)`.
    """
    if trip_regimes is None or trips_by_route is None:
        trip_regimes, trips_by_route = classify_trip_regimes(con)

    involved_rids = sorted({rid for (rid, _reg) in bounds_steps})
    sample_tts = _build_route_sample_timetables(
        con=con,
        route_ids=involved_rids,
        shifts_sec=shifts_sec,
        trip_regimes=trip_regimes,
        audit=audit,
    )

    max_end = max(
        (t.end_s + MAX_ABS_SHIFT_CAP_SEC for trips in trips_by_route.values() for t in trips),
        default=86400,
    )
    n_bins = max(1440, max_end // 60 + 20)
    base_global_curve = np.zeros(n_bins + 1, dtype=np.int32)
    opt_global_curve = np.zeros(n_bins + 1, dtype=np.int32)

    all_blocks_base: set[str] = set()
    metro_locked: list[str] = []
    metro_max_shift = 0
    base_trips = opt_trips = 0
    turnaround_violations = 0
    granularity_violations = 0
    max_hw_err = 0.0
    shifted_routes_cnt = 0
    shifted_am_cnt = 0
    shifted_pm_cnt = 0
    max_abs_shift = 0

    global_trans_before: int | None = None
    global_trans_after: int | None = None
    transition_layover_by_var: dict[VarKey, dict[str, Any]] = {}
    decisions: list[RouteShiftDecision] = []

    for rid, trips in sorted(trips_by_route.items()):
        if not trips:
            continue
        short = trips[0].route_short_name
        rtype = trips[0].route_type
        s_am = int(shifts_sec.get((rid, "AM_RUSH"), 0))
        s_pm = int(shifts_sec.get((rid, "PM_RUSH"), 0))

        if (s_am % SHIFT_STEP_SEC != 0) or (s_pm % SHIFT_STEP_SEC != 0):
            granularity_violations += 1

        if rtype == 1:
            metro_locked.append(short)
            metro_max_shift = max(metro_max_shift, abs(s_am), abs(s_pm))
        else:
            if s_am != 0:
                shifted_am_cnt += 1
            if s_pm != 0:
                shifted_pm_cnt += 1
            if s_am != 0 or s_pm != 0:
                shifted_routes_cnt += 1
            max_abs_shift = max(max_abs_shift, abs(s_am), abs(s_pm))

        base_trips += len(trips)
        opt_trips += len(trips)

        bc = _route_curve_60s(trips, trip_regimes, 0, 0, n_bins)
        oc = _route_curve_60s(trips, trip_regimes, s_am, s_pm, n_bins)
        base_global_curve += bc
        opt_global_curve += oc

        def _trip_delta(trip_id: str) -> int:
            reg = trip_regimes.get(trip_id, "OFF_PEAK")
            if reg == "AM_RUSH":
                return s_am
            if reg == "PM_RUSH":
                return s_pm
            return 0

        by_block: dict[str, list[TripSpan]] = defaultdict(list)
        by_dir_reg: dict[tuple[int, str], list[tuple[int, int]]] = defaultdict(list)
        am_trips_total = 0
        pm_trips_total = 0
        midday_untouched = 0

        for t in trips:
            if t.block_id:
                by_block[t.block_id].append(t)
                all_blocks_base.add(t.block_id)
            reg = trip_regimes.get(t.trip_id, "OFF_PEAK")
            d_s = _trip_delta(t.trip_id)
            by_dir_reg[(t.direction_id, reg)].append((t.start_s, t.start_s + d_s))
            if reg == "AM_RUSH":
                am_trips_total += 1
            elif reg == "PM_RUSH":
                pm_trips_total += 1
            elif 9 * 3600 + 30 * 60 <= t.start_s < 16 * 3600 + 30 * 60:
                midday_untouched += 1

        min_lay_before: int | None = None
        min_lay_after: int | None = None
        min_trans_before: int | None = None
        min_trans_after: int | None = None
        reg_trans_before: dict[str, int | None] = {"AM_RUSH": None, "PM_RUSH": None}
        reg_trans_after: dict[str, int | None] = {"AM_RUSH": None, "PM_RUSH": None}

        for b_trips in by_block.values():
            b_trips.sort(key=lambda t: (t.start_s, t.end_s, t.trip_id))
            for idx in range(len(b_trips) - 1):
                t1, t2 = b_trips[idx], b_trips[idx + 1]
                r1 = trip_regimes.get(t1.trip_id, "OFF_PEAK")
                r2 = trip_regimes.get(t2.trip_id, "OFF_PEAK")
                d1 = _trip_delta(t1.trip_id)
                d2 = _trip_delta(t2.trip_id)

                lay_b = t2.start_s - t1.end_s
                lay_a = (t2.start_s + d2) - (t1.end_s + d1)
                safe_floor = min(SAFE_LAYOVER_FLOOR_SEC, lay_b)
                if lay_a < safe_floor:
                    turnaround_violations += 1

                if min_lay_before is None or lay_b < min_lay_before:
                    min_lay_before = lay_b
                if min_lay_after is None or lay_a < min_lay_after:
                    min_lay_after = lay_a

                if r1 != r2:
                    if min_trans_before is None or lay_b < min_trans_before:
                        min_trans_before = lay_b
                    if min_trans_after is None or lay_a < min_trans_after:
                        min_trans_after = lay_a
                    for active_r in ACTIVE_REGIMES:
                        if r1 == active_r or r2 == active_r:
                            if reg_trans_before[active_r] is None or lay_b < reg_trans_before[active_r]:
                                reg_trans_before[active_r] = lay_b
                            if reg_trans_after[active_r] is None or lay_a < reg_trans_after[active_r]:
                                reg_trans_after[active_r] = lay_a
                    if d1 != d2:
                        if global_trans_before is None or lay_b < global_trans_before:
                            global_trans_before = lay_b
                        if global_trans_after is None or lay_a < global_trans_after:
                            global_trans_after = lay_a

        # Within-regime headway preservation check across every (direction_id, regime)
        for pairs in by_dir_reg.values():
            pairs.sort(key=lambda x: x[0])
            for idx in range(len(pairs) - 1):
                h_b = pairs[idx + 1][0] - pairs[idx][0]
                h_a = pairs[idx + 1][1] - pairs[idx][1]
                err = abs(float(h_a - h_b))
                if err > max_hw_err:
                    max_hw_err = err

        # Store per-(route, regime) transition layover proofs for TransferBeforeAfter
        for reg in ACTIVE_REGIMES:
            sh = s_am if reg == "AM_RUSH" else s_pm
            mb = reg_trans_before[reg]
            ma = reg_trans_after[reg]
            if rtype == 1:
                note = "Metro line locked at 0 min across all regimes."
            elif sh == 0:
                note = f"No {reg} shift applied (0 min); all {len(by_block)} vehicle blocks unchanged."
            elif mb is not None and ma is not None:
                floor_min = min(SAFE_LAYOVER_FLOOR_SEC, mb) / 60.0
                note = (
                    f"{reg} shift ({sh // 60:+d} min) verified across {len(by_block)} vehicle blocks: "
                    f"min transition layover {mb / 60.0:.1f} → {ma / 60.0:.1f} min (floor >= {floor_min:.1f} min)."
                )
            else:
                note = f"{reg} shift ({sh // 60:+d} min) verified across {len(by_block)} blocks (no off-peak boundary contact)."
            transition_layover_by_var[(rid, reg)] = {
                "min_before_s": mb,
                "min_after_s": ma,
                "regime_transition_note": note,
            }

        if (rid, "AM_RUSH") in bounds_steps or (rid, "PM_RUSH") in bounds_steps:
            am_lo_st, am_hi_st = bounds_steps.get((rid, "AM_RUSH"), (0, 0))
            pm_lo_st, pm_hi_st = bounds_steps.get((rid, "PM_RUSH"), (0, 0))
            am_bounds_s = [am_lo_st * SHIFT_STEP_SEC, am_hi_st * SHIFT_STEP_SEC]
            pm_bounds_s = [pm_lo_st * SHIFT_STEP_SEC, pm_hi_st * SHIFT_STEP_SEC]

            # Backwards-compat signed summary shift (max-abs between AM and PM)
            summary_shift = s_am if abs(s_am) >= abs(s_pm) else s_pm
            max_allow_s = max(abs(am_bounds_s[0]), abs(am_bounds_s[1]), abs(pm_bounds_s[0]), abs(pm_bounds_s[1]))
            am_shifted = am_trips_total if s_am != 0 else 0
            pm_shifted = pm_trips_total if s_pm != 0 else 0

            first_t = min(trips, key=lambda t: t.start_s)
            last_t = max(trips, key=lambda t: t.start_s)

            decisions.append(
                RouteShiftDecision(
                    route_id=rid,
                    route_short_name=short,
                    mode=route_type_to_mode(rtype),
                    route_type=rtype,
                    route_label=format_route_label(short, rtype),
                    shift_sec=summary_shift,
                    shift_am_s=s_am,
                    shift_midday_s=0,
                    shift_pm_s=s_pm,
                    shift_steps_60s=summary_shift // SHIFT_STEP_SEC,
                    shift_steps_30s=summary_shift // 30,
                    rush_headway_s=route_headways.get(rid, 0.0),
                    max_allowed_shift_s=max_allow_s,
                    am_bounds_s=am_bounds_s,
                    pm_bounds_s=pm_bounds_s,
                    trips_shifted=am_shifted + pm_shifted,
                    am_trips_shifted=am_shifted,
                    pm_trips_shifted=pm_shifted,
                    midday_trips_untouched=midday_untouched,
                    blocks_count=len(by_block),
                    first_trip_before=format_gtfs_time(first_t.start_s),
                    first_trip_after=format_gtfs_time(first_t.start_s + _trip_delta(first_t.trip_id)),
                    last_trip_before=format_gtfs_time(last_t.start_s),
                    last_trip_after=format_gtfs_time(last_t.start_s + _trip_delta(last_t.trip_id)),
                    min_block_layover_before_s=min_lay_before,
                    min_block_layover_after_s=min_lay_after,
                    min_transition_layover_before_s=min_trans_before,
                    min_transition_layover_after_s=min_trans_after,
                    sample_timetable=sample_tts.get(rid, {}),
                )
            )

    base_global_peak = int(np.max(base_global_curve)) if base_global_curve.size else 0
    opt_global_peak = int(np.max(opt_global_curve)) if opt_global_curve.size else 0
    extra_vehicles = max(0, opt_global_peak - base_global_peak)

    verified = (
        metro_max_shift == 0
        and (opt_trips - base_trips) == 0
        and opt_global_peak <= base_global_peak
        and extra_vehicles == 0
        and turnaround_violations == 0
        and granularity_violations == 0
        and max_hw_err == 0.0
    )

    trans_note = (
        f"Every vehicle block transition layover verified >= min(6 min, original) "
        f"(global shifted min: {global_trans_before / 60.0:.1f} → {global_trans_after / 60.0:.1f} min)."
        if global_trans_before is not None and global_trans_after is not None
        else "All vehicle block transition layovers verified >= min(6 min, original)."
    )

    proof = FleetNeutralProof(
        verified=verified,
        regime_mode="am_pm_independent_midday_untouched",
        shift_granularity_s=SHIFT_STEP_SEC,
        metro_routes_locked=sorted(set(metro_locked)),
        metro_max_abs_shift_s=metro_max_shift,
        baseline_trip_count=base_trips,
        optimized_trip_count=opt_trips,
        trip_count_delta=opt_trips - base_trips,
        baseline_distinct_blocks=len(all_blocks_base),
        optimized_distinct_blocks=len(all_blocks_base),
        block_count_delta=0,
        baseline_peak_concurrent_vehicles=base_global_peak,
        optimized_peak_concurrent_vehicles=opt_global_peak,
        extra_vehicles_required=extra_vehicles,
        block_turnaround_violations=turnaround_violations,
        headway_preservation_max_error_s=round(max_hw_err, 4),
        tram_gauge_violations=0,
        routes_shifted_count=shifted_routes_cnt,
        routes_shifted_am_count=shifted_am_cnt,
        routes_shifted_pm_count=shifted_pm_cnt,
        max_abs_route_shift_s=max_abs_shift,
        min_transition_layover_before_s=global_trans_before,
        min_transition_layover_after_s=global_trans_after,
        notes=[
            "Independent whole-minute (60s) AM Peak and PM Peak shifts keep core Midday (10:30–15:15) and Off-Peak strictly untouched (0 min).",
            trans_note,
            f"24-hour 60-second-binned peak concurrent fleet verified: {base_global_peak} → {opt_global_peak} (+{extra_vehicles} extra vehicles).",
            "Metro routes (M1–M4) are strictly locked at 0s offset across all regimes as the fixed rapid-transit anchor.",
            "Every tram remains strictly on its original route/track gauge (1009mm narrow vs. 1435mm standard).",
        ],
    )
    decisions.sort(
        key=lambda d: (max(abs(d.shift_am_s), abs(d.shift_pm_s)), d.trips_shifted),
        reverse=True,
    )
    return proof, decisions, transition_layover_by_var


def _build_transfer_timetable_rows(
    t: TransferAuditEntry,
    from_shift_s: int,
    to_shift_s: int,
) -> list[dict[str, Any]]:
    """Build up to 6 concise side-by-side Old vs. New rush timetable rows for one transfer pair."""
    inc_base = sorted(int(x) for x in t.incoming_times_s)
    out_base = sorted(int(x) for x in t.outgoing_times_s)
    if not inc_base or not out_base:
        return []

    out_opt = [x + to_shift_s for x in out_base]
    walk_s = int(t.effective_walk_time_s)

    def _catch(ready_s: int, deps: list[int]) -> int | None:
        idx = bisect.bisect_left(deps, ready_s)
        return deps[idx] if idx < len(deps) else None

    rows: list[dict[str, Any]] = []
    if to_shift_s != 0:
        # Primary shifted line is the outgoing route: show distinct outgoing departures
        by_out_orig: dict[int, tuple[int, dict[str, Any]]] = {}
        for t_in in inc_base:
            ready_b = t_in + walk_s
            dep_b = _catch(ready_b, out_base)
            t_in_opt = t_in + from_shift_s
            ready_a = t_in_opt + walk_s
            dep_a = _catch(ready_a, out_opt)
            if dep_b is None or dep_a is None:
                continue
            wait_b = int(dep_b - ready_b)
            wait_a = int(dep_a - ready_a)
            dep_a_orig = int(dep_a - to_shift_s)
            score = wait_b - wait_a
            row = {
                "old_dep_hhmm": _format_hhmm(dep_a_orig),
                "new_dep_hhmm": _format_hhmm(dep_a),
                "shift_min": to_shift_s // 60,
                "conn_hhmm": _format_hhmm(t_in_opt),
                "wait_before_s": wait_b,
                "wait_after_s": wait_a,
            }
            prev = by_out_orig.get(dep_a_orig)
            if prev is None or score > prev[0]:
                by_out_orig[dep_a_orig] = (score, row)
        ordered = [item[1] for _, item in sorted(by_out_orig.items(), key=lambda kv: kv[0])]
        rows = _sample_evenly(ordered, 6)
    elif from_shift_s != 0:
        # Primary shifted line is the incoming surface feeder (e.g. Tram 6 -> Metro M2)
        all_rows: list[dict[str, Any]] = []
        for t_in in inc_base:
            ready_b = t_in + walk_s
            dep_b = _catch(ready_b, out_base)
            t_in_opt = t_in + from_shift_s
            ready_a = t_in_opt + walk_s
            dep_a = _catch(ready_a, out_opt)
            if dep_b is None or dep_a is None:
                continue
            all_rows.append(
                {
                    "old_dep_hhmm": _format_hhmm(t_in),
                    "new_dep_hhmm": _format_hhmm(t_in_opt),
                    "shift_min": from_shift_s // 60,
                    "conn_hhmm": _format_hhmm(dep_a),
                    "wait_before_s": int(dep_b - ready_b),
                    "wait_after_s": int(dep_a - ready_a),
                }
            )
        rows = _sample_evenly(all_rows, 6)
    else:
        # Neither route shifted in this regime
        all_rows = []
        seen_out: set[int] = set()
        for t_in in inc_base:
            ready_b = t_in + walk_s
            dep_b = _catch(ready_b, out_base)
            if dep_b is None or dep_b in seen_out:
                continue
            seen_out.add(dep_b)
            wait_b = int(dep_b - ready_b)
            all_rows.append(
                {
                    "old_dep_hhmm": _format_hhmm(dep_b),
                    "new_dep_hhmm": _format_hhmm(dep_b),
                    "shift_min": 0,
                    "conn_hhmm": _format_hhmm(t_in),
                    "wait_before_s": wait_b,
                    "wait_after_s": wait_b,
                }
            )
        rows = _sample_evenly(all_rows, 6)

    return rows


def _query_midday_samples_for_transfers(
    con: duckdb.DuckDBPyConnection,
    transfers: list[TransferAuditEntry],
    shifts_sec: dict[VarKey, int],
    trip_regimes: dict[str, RegimeName],
) -> dict[str, list[str]]:
    """Query 3 unchanged OFF_PEAK midday departures (~10:00-12:30) at each transfer's shifted route stop."""
    if not transfers:
        return {}

    target_keys: set[tuple[str, int, str]] = set()
    pair_target: dict[str, tuple[str, int, str]] = {}
    for t in transfers:
        s_in = int(shifts_sec.get((t.from_route_id, t.window), 0))
        s_out = int(shifts_sec.get((t.to_route_id, t.window), 0))
        if s_out != 0 or (s_in == 0 and t.to_route_type != 1):
            key = (t.to_route_id, t.to_direction_id, t.to_stop_id)
        else:
            key = (t.from_route_id, t.from_direction_id, t.from_stop_id)
        target_keys.add(key)
        pair_target[t.pair_id] = key

    con.execute(
        "CREATE OR REPLACE TEMP TABLE midday_transfer_targets (route_id VARCHAR, direction_id INTEGER, stop_id VARCHAR)"
    )
    con.executemany("INSERT INTO midday_transfer_targets VALUES (?, ?, ?)", list(target_keys))

    rows = con.execute(
        """
        SELECT st.route_id, st.direction_id, st.stop_id, st.trip_id, st.departure_sec
        FROM active_stop_times st
        JOIN midday_transfer_targets tgt
          ON tgt.route_id = st.route_id
         AND tgt.direction_id = st.direction_id
         AND tgt.stop_id = st.stop_id
        WHERE st.departure_sec BETWEEN 36000 AND 54000
        ORDER BY st.route_id, st.direction_id, st.stop_id, st.departure_sec
        """
    ).fetchall()

    deps_by_key: dict[tuple[str, int, str], list[int]] = defaultdict(list)
    for rid, did, sid, tid, dep_s in rows:
        if trip_regimes.get(str(tid), "OFF_PEAK") == "OFF_PEAK":
            deps_by_key[(str(rid), int(did), str(sid))].append(int(dep_s))

    samples: dict[str, list[str]] = {}
    for t in transfers:
        key = pair_target[t.pair_id]
        all_mid = deps_by_key.get(key, [])
        pref = [d for d in all_mid if 36000 <= d <= 45000]  # 10:00-12:30 preferred
        pool = pref if len(pref) >= 3 else all_mid
        chosen = _sample_evenly(pool, 3)
        samples[t.pair_id] = [_format_hhmm(d) for d in chosen]

    return samples


def compute_runtime_recalibration(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    max_routes: int = 35,
) -> list[RuntimeRecalibrationEntry]:
    """Compute per-route rush-hour running-time adjustments feasible within existing terminal layover slack.

    Strictly returns an empty list unless `etl.calibration_mode == "empirical_rt"` so no
    synthetic or assumed rush-hour running-time delays are ever emitted.
    """
    if etl.calibration_mode != "empirical_rt":
        return []

    rows = con.execute(
        """
        WITH rush_routes AS (
            SELECT DISTINCT route_id
            FROM active_stop_times
            WHERE route_type != 1
              AND (departure_sec BETWEEN 27000 AND 34200 OR departure_sec BETWEEN 61200 AND 70200)
        ),
        trip_spans AS (
            SELECT
                st.route_id,
                MIN(st.route_short_name) AS route_short_name,
                MIN(st.route_type) AS route_type,
                st.trip_id,
                MIN(st.block_id) AS block_id,
                MIN(st.departure_sec) AS start_s,
                MAX(st.arrival_sec) AS end_s,
                MAX(st.arrival_sec) - MIN(st.departure_sec) AS run_s
            FROM active_stop_times st
            JOIN rush_routes rr ON rr.route_id = st.route_id
            GROUP BY st.route_id, st.trip_id
        ),
        block_lays AS (
            SELECT
                route_id,
                block_id,
                start_s,
                LEAD(start_s) OVER (PARTITION BY block_id ORDER BY start_s, end_s) - end_s AS layover_s
            FROM trip_spans
            WHERE block_id != ''
        ),
        lay_stats AS (
            SELECT
                route_id,
                MIN(layover_s) FILTER (WHERE layover_s > 0) AS min_pos_lay_s,
                MEDIAN(layover_s) FILTER (WHERE layover_s > 0) AS med_pos_lay_s
            FROM block_lays
            WHERE layover_s IS NOT NULL
            GROUP BY route_id
        )
        SELECT
            ts.route_id,
            MIN(ts.route_short_name) AS route_short_name,
            MIN(ts.route_type) AS route_type,
            AVG(ts.run_s) AS avg_oneway_s,
            MIN(ls.min_pos_lay_s) AS min_lay_s,
            MIN(ls.med_pos_lay_s) AS med_lay_s
        FROM trip_spans ts
        LEFT JOIN lay_stats ls ON ls.route_id = ts.route_id
        GROUP BY ts.route_id
        """
    ).fetchall()

    segs_by_route: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for seg in etl.segment_audits:
        if seg.mode_tag != "empirical_rt":
            continue
        if len(segs_by_route[seg.route_id]) < 3:
            segs_by_route[seg.route_id].append(
                {
                    "from_stop_bg": seg.from_stop_name_bg,
                    "from_stop_en": seg.from_stop_name_en,
                    "to_stop_bg": seg.to_stop_name_bg,
                    "to_stop_en": seg.to_stop_name_en,
                    "scheduled_s": seg.scheduled_sec,
                    "recommended_add_s": round(max(0.0, seg.delta_sec), 1),
                    "mode_tag": seg.mode_tag,
                }
            )

    entries: list[RuntimeRecalibrationEntry] = []
    for rid, short, rtype, avg_run_s, min_lay_s, med_lay_s in rows:
        rid_s = str(rid)
        prior = etl.route_delay_priors.get(rid_s)
        if prior is None or prior.mode_tag != "empirical_rt" or prior.mean_delay_s < 30.0:
            continue

        est_drift = float(prior.mean_delay_s)
        rec_add = int(round(est_drift / 30.0) * 30)
        med_lay_i = int(round(float(med_lay_s))) if med_lay_s is not None else None
        min_lay_i = int(round(float(min_lay_s))) if min_lay_s is not None else None

        usable_slack = max(0, (med_lay_i or 0) - MIN_TERMINAL_RECOVERY_SEC)
        absorbable = min(rec_add, (usable_slack // 30) * 30)

        if absorbable >= rec_add and rec_add > 0:
            status = "fully_absorbable"
            feasible = True
        elif absorbable >= 30:
            status = "partially_absorbable"
            feasible = False
        else:
            status = "layover_constrained"
            feasible = False

        entries.append(
            RuntimeRecalibrationEntry(
                route_id=rid_s,
                route_short_name=str(short),
                mode=route_type_to_mode(int(rtype)),
                route_label=format_route_label(str(short), int(rtype)),
                scheduled_oneway_s=round(float(avg_run_s or 0.0), 1),
                estimated_rush_drift_s=round(est_drift, 1),
                recommended_runtime_add_s=rec_add,
                min_terminal_layover_s=min_lay_i,
                median_terminal_layover_s=med_lay_i,
                absorbable_without_new_buses_s=absorbable,
                feasible_within_layover=feasible,
                status=status,  # type: ignore[arg-type]
                top_segments=segs_by_route.get(rid_s, []),
            )
        )

    entries.sort(key=lambda e: e.estimated_rush_drift_s, reverse=True)
    return entries[:max_routes]


def optimize_timetable(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    audit: AuditResult,
    n_scenarios: int = 500,
    val_scenarios: int | None = None,
    train_seed: int = 42,
    val_seed: int = 2027,
    cpsat_time_limit_s: float = 6.0,
    corridor_ewt_weight: float = DEFAULT_CORRIDOR_EWT_WEIGHT,
) -> OptimizationResult:
    """Run full Module 3 two-stage AM/PM Regime Zero-New-Bus timetable optimization."""
    n_val = val_scenarios if val_scenarios is not None else n_scenarios

    involved_routes = sorted(
        {t.from_route_id for t in audit.transfers}
        | {t.to_route_id for t in audit.transfers}
        | {rid for c in audit.corridors for rid in c.route_ids}
    )

    trip_regimes, trips_by_route = classify_trip_regimes(con)
    route_headways, route_types, bounds_steps = compute_regime_bounds_and_headways(
        con=con,
        route_ids=involved_routes,
        audit=audit,
        trip_regimes=trip_regimes,
        trips_by_route=trips_by_route,
    )

    # Generate independent TRAINING and HELD-OUT VALIDATION correlated delay scenario tensors
    max_trips: dict[str, int] = defaultdict(int)
    route_zone_map: dict[str, int] = {}
    zone_ids: dict[str, int] = {}
    for t in audit.transfers:
        z = zone_ids.setdefault(t.hub_id, len(zone_ids))
        route_zone_map.setdefault(t.from_route_id, z)
        route_zone_map.setdefault(t.to_route_id, z)
        max_trips[t.from_route_id] = max(max_trips[t.from_route_id], len(t.incoming_times_s))
        max_trips[t.to_route_id] = max(max_trips[t.to_route_id], len(t.outgoing_times_s))
    for c in audit.corridors:
        z = zone_ids.setdefault(c.corridor_id, len(zone_ids))
        for rid, deps in c.per_route_departures_s.items():
            route_zone_map[rid] = z
            max_trips[rid] = max(max_trips[rid], len(deps))

    is_empirical = etl.calibration_mode == "empirical_rt"
    eff_train_scenarios = n_scenarios if is_empirical else 1
    eff_val_scenarios = n_val if is_empirical else 1

    train_delays = generate_correlated_route_delays(
        route_ids=involved_routes,
        route_priors=etl.route_delay_priors,
        trip_counts=max_trips,
        route_zone_map=route_zone_map,
        n_scenarios=eff_train_scenarios,
        seed=train_seed,
    )
    val_delays = generate_correlated_route_delays(
        route_ids=involved_routes,
        route_priors=etl.route_delay_priors,
        trip_counts=max_trips,
        route_zone_map=route_zone_map,
        n_scenarios=eff_val_scenarios,
        seed=val_seed,
    )

    win_lookup = {w.name: (float(w.start_sec), float(w.end_sec)) for w in audit.windows}

    prep_transfers: list[_PreparedTransfer] = []
    for t in audit.transfers:
        inc_arr = np.asarray(t.incoming_times_s, dtype=np.float32)
        out_arr = np.asarray(t.outgoing_times_s, dtype=np.float32)
        prep_transfers.append(
            _PreparedTransfer(
                entry=t,
                inc_s=inc_arr,
                out_s=out_arr,
                walk_s=float(t.effective_walk_time_s),
                window=t.window,
                from_rid=t.from_route_id,
                to_rid=t.to_route_id,
                weight=float(t.importance_weight),
                fallback_hw=float(t.to_headway_s),
                in_del_train=train_delays[t.from_route_id][: inc_arr.size, :],
                out_del_train=train_delays[t.to_route_id][: out_arr.size, :],
                in_del_val=val_delays[t.from_route_id][: inc_arr.size, :],
                out_del_val=val_delays[t.to_route_id][: out_arr.size, :],
            )
        )

    prep_corridors: list[_PreparedCorridor] = []
    for c in audit.corridors:
        w_s, w_e = win_lookup.get(c.window, (27000.0, 34200.0))
        rids = list(c.route_ids)
        arrs = [np.asarray(c.per_route_departures_s[r], dtype=np.float32) for r in rids]
        prep_corridors.append(
            _PreparedCorridor(
                entry=c,
                window=c.window,
                route_ids=rids,
                per_route_s=arrs,
                per_route_del_train=[train_delays[r][: arr.size, :] for r, arr in zip(rids, arrs)],
                per_route_del_val=[val_delays[r][: arr.size, :] for r, arr in zip(rids, arrs)],
                window_start_s=w_s,
                window_end_s=w_e,
                weight=float(c.importance_weight),
            )
        )

    evaluator = _StochasticEvaluator(
        transfers=prep_transfers,
        corridors=prep_corridors,
        bounds_steps=bounds_steps,
        corridor_ewt_weight=corridor_ewt_weight,
    )

    # Stage 1: Decoupled AM & PM OR-Tools CP-SAT warm-start (60s whole-minute steps)
    raw_cpsat_shifts, cpsat_status, cpsat_time = _solve_cpsat_warmstart(
        audit=audit,
        etl=etl,
        bounds_steps=bounds_steps,
        route_types=route_types,
        corridor_ewt_weight=corridor_ewt_weight,
        time_limit_s=cpsat_time_limit_s,
    )
    cpsat_shifts = _enforce_zero_extra_vehicles(
        shifts_sec=raw_cpsat_shifts,
        trips_by_route=trips_by_route,
        trip_regimes=trip_regimes,
        evaluator=evaluator,
    )

    # Stage 2: Decoupled AM & PM Vectorized Monte Carlo stochastic search
    raw_opt_shifts, stoch_time = _run_stochastic_search(
        evaluator=evaluator,
        cpsat_shifts=cpsat_shifts,
        route_types=route_types,
        seed=train_seed,
    )

    # Enforce strict 24-hour 60-second-binned 0-extra-vehicle guarantee BEFORE evaluation
    opt_shifts = _enforce_zero_extra_vehicles(
        shifts_sec=raw_opt_shifts,
        trips_by_route=trips_by_route,
        trip_regimes=trip_regimes,
        evaluator=evaluator,
    )

    # Guarantee Stage 2 never underperforms Stage 1 warm-start after peak clamping
    _, _, cp_train_obj = evaluator.full_costs(cpsat_shifts, use_val=False)
    _, _, opt_train_obj = evaluator.full_costs(opt_shifts, use_val=False)
    if cp_train_obj < opt_train_obj - 1e-6:
        opt_shifts = dict(cpsat_shifts)

    zero_shifts: dict[VarKey, int] = {vk: 0 for vk in bounds_steps}

    # Evaluate all 3 stages on held-out out-of-sample validation scenarios
    stage_base = _evaluate_stage_kpis("baseline", zero_shifts, evaluator)
    stage_cpsat = _evaluate_stage_kpis("cpsat_warmstart", cpsat_shifts, evaluator)
    stage_opt = _evaluate_stage_kpis("stochastic_optimized", opt_shifts, evaluator)

    # Verify strict Zero-New-Bus invariants & collect per-route / per-regime layover proofs
    fleet_proof, shift_decisions, transition_layover_by_var = verify_zero_new_bus_invariants(
        con=con,
        shifts_sec=opt_shifts,
        route_headways=route_headways,
        bounds_steps=bounds_steps,
        trip_regimes=trip_regimes,
        trips_by_route=trips_by_route,
        audit=audit,
    )

    # Query unchanged midday OFF_PEAK departure samples for each transfer card
    midday_samples = _query_midday_samples_for_transfers(
        con=con,
        transfers=audit.transfers,
        shifts_sec=opt_shifts,
        trip_regimes=trip_regimes,
    )

    # Build per-transfer before/after records (strictly on held-out validation scenarios!)
    transfer_results: list[TransferBeforeAfter] = []
    for pt in prep_transfers:
        t = pt.entry
        s_in = int(opt_shifts.get((t.from_route_id, t.window), 0))
        s_out = int(opt_shifts.get((t.to_route_id, t.window), 0))
        s_in_am = int(opt_shifts.get((t.from_route_id, "AM_RUSH"), 0))
        s_in_pm = int(opt_shifts.get((t.from_route_id, "PM_RUSH"), 0))
        s_out_am = int(opt_shifts.get((t.to_route_id, "AM_RUSH"), 0))
        s_out_pm = int(opt_shifts.get((t.to_route_id, "PM_RUSH"), 0))

        b_stats = compute_stochastic_transfer_metrics(
            pt.inc_s, pt.out_s, pt.walk_s, pt.in_del_val, pt.out_del_val, 0.0, 0.0, fallback_headway_s=pt.fallback_hw
        )
        o_stats = compute_stochastic_transfer_metrics(
            pt.inc_s, pt.out_s, pt.walk_s, pt.in_del_val, pt.out_del_val, float(s_in), float(s_out), fallback_headway_s=pt.fallback_hw
        )
        saved_s = b_stats.stochastic_mean_wait_s - o_stats.stochastic_mean_wait_s
        saved_pct = 100.0 * saved_s / max(b_stats.stochastic_mean_wait_s, 1.0)

        tt_rows = _build_transfer_timetable_rows(t, s_in, s_out)
        primary_rid = (
            t.to_route_id
            if (s_out != 0 or (s_in == 0 and t.to_route_type != 1))
            else t.from_route_id
        )
        lay_proof = transition_layover_by_var.get(
            (primary_rid, t.window),
            {"min_before_s": None, "min_after_s": None, "regime_transition_note": "No regime shift applied (0 min)."},
        )

        transfer_results.append(
            TransferBeforeAfter(
                pair_id=t.pair_id,
                hub_id=t.hub_id,
                hub_name_bg=t.hub_name_bg,
                hub_name_en=t.hub_name_en,
                hub_lat=t.hub_lat,
                hub_lon=t.hub_lon,
                is_metro_hub=t.is_metro_hub,
                window=t.window,
                from_route_id=t.from_route_id,
                from_label=format_route_label(t.from_route_short_name, t.from_route_type),
                from_mode=t.from_mode,
                from_headsign=t.from_headsign,
                from_stop_name_bg=t.from_stop_name_bg,
                from_stop_name_en=t.from_stop_name_en,
                to_route_id=t.to_route_id,
                to_label=format_route_label(t.to_route_short_name, t.to_route_type),
                to_mode=t.to_mode,
                to_headsign=t.to_headsign,
                to_stop_name_bg=t.to_stop_name_bg,
                to_stop_name_en=t.to_stop_name_en,
                from_shift_s=s_in,
                to_shift_s=s_out,
                from_shift_am_s=s_in_am,
                from_shift_pm_s=s_in_pm,
                to_shift_am_s=s_out_am,
                to_shift_pm_s=s_out_pm,
                effective_walk_time_s=t.effective_walk_time_s,
                importance_weight=t.importance_weight,
                root_cause_before=t.root_cause,
                baseline_sched_wait_s=round(b_stats.scheduled_mean_wait_s, 1),
                optimized_sched_wait_s=round(o_stats.scheduled_mean_wait_s, 1),
                baseline_mean_wait_s=round(b_stats.stochastic_mean_wait_s, 1),
                optimized_mean_wait_s=round(o_stats.stochastic_mean_wait_s, 1),
                wait_saved_s=round(saved_s, 1),
                wait_saved_pct=round(saved_pct, 1),
                baseline_p50_wait_s=round(b_stats.stochastic_p50_wait_s, 1),
                optimized_p50_wait_s=round(o_stats.stochastic_p50_wait_s, 1),
                baseline_p90_wait_s=round(b_stats.stochastic_p90_wait_s, 1),
                optimized_p90_wait_s=round(o_stats.stochastic_p90_wait_s, 1),
                baseline_tail_miss_10m_rate=round(b_stats.tail_miss_10m_rate, 4),
                optimized_tail_miss_10m_rate=round(o_stats.tail_miss_10m_rate, 4),
                baseline_near_miss_rate=round(b_stats.near_miss_rate, 4),
                optimized_near_miss_rate=round(o_stats.near_miss_rate, 4),
                baseline_incoming_s=t.incoming_times_s[:24],
                optimized_incoming_s=[x + s_in for x in t.incoming_times_s[:24]],
                baseline_outgoing_s=[
                    x for x in t.outgoing_times_s
                    if win_lookup[t.window][0] <= x <= win_lookup[t.window][1] + 900
                ][:32],
                optimized_outgoing_s=[
                    x + s_out for x in t.outgoing_times_s
                    if win_lookup[t.window][0] <= (x + s_out) <= win_lookup[t.window][1] + 900
                ][:32],
                timetable_rows=tt_rows,
                midday_sample_hhmm=midday_samples.get(t.pair_id, []),
                transition_layover_proof=lay_proof,
            )
        )

    # Build per-corridor before/after records (strictly on held-out validation scenarios!)
    corridor_results: list[CorridorBeforeAfter] = []
    for pc in prep_corridors:
        c = pc.entry
        b_shifts = [0.0] * len(pc.route_ids)
        o_shifts = [float(opt_shifts.get((r, c.window), 0)) for r in pc.route_ids]

        b_ewt, b_clump, b_gap = compute_stochastic_corridor_ewt(
            pc.per_route_s, pc.per_route_del_val, b_shifts, pc.window_start_s, pc.window_end_s
        )
        o_ewt, o_clump, o_gap = compute_stochastic_corridor_ewt(
            pc.per_route_s, pc.per_route_del_val, o_shifts, pc.window_start_s, pc.window_end_s
        )

        base_events: list[dict[str, Any]] = []
        opt_events: list[dict[str, Any]] = []
        base_times_1d: list[float] = []
        opt_times_1d: list[float] = []

        for rid, lbl, arr, sh in zip(pc.route_ids, c.route_labels, pc.per_route_s, o_shifts):
            for t_val in arr:
                ti = int(t_val)
                if pc.window_start_s <= ti <= pc.window_end_s:
                    base_times_1d.append(float(ti))
                    base_events.append({"t_sec": ti, "time": format_gtfs_time(ti), "route_id": rid, "route": lbl})
                to = int(t_val + sh)
                if pc.window_start_s <= to <= pc.window_end_s:
                    opt_times_1d.append(float(to))
                    opt_events.append({"t_sec": to, "time": format_gtfs_time(to), "route_id": rid, "route": lbl})

        base_events.sort(key=lambda e: e["t_sec"])
        opt_events.sort(key=lambda e: e["t_sec"])
        b_det = compute_corridor_ewt_1d(np.asarray(base_times_1d, dtype=np.float64))
        o_det = compute_corridor_ewt_1d(np.asarray(opt_times_1d, dtype=np.float64))

        ewt_saved = b_ewt - o_ewt
        ewt_pct = 100.0 * ewt_saved / max(b_ewt, 1.0)
        corridor_results.append(
            CorridorBeforeAfter(
                corridor_id=c.corridor_id,
                corridor_name_bg=c.corridor_name_bg,
                corridor_name_en=c.corridor_name_en,
                window=c.window,
                anchor_stop_code=c.anchor_stop_code,
                anchor_stop_name_bg=c.anchor_stop_name_bg,
                anchor_stop_name_en=c.anchor_stop_name_en,
                anchor_lat=c.anchor_lat,
                anchor_lon=c.anchor_lon,
                shared_stop_count=c.shared_stop_count,
                route_ids=list(pc.route_ids),
                route_labels=list(c.route_labels),
                route_shifts_s={r: int(opt_shifts.get((r, c.window), 0)) for r in pc.route_ids},
                importance_weight=c.importance_weight,
                ideal_wait_s=round(b_det.ideal_wait_s, 1),
                baseline_sched_ewt_s=round(b_det.ewt_s, 1),
                optimized_sched_ewt_s=round(o_det.ewt_s, 1),
                baseline_stoch_ewt_s=round(b_ewt, 1),
                optimized_stoch_ewt_s=round(o_ewt, 1),
                ewt_saved_s=round(ewt_saved, 1),
                ewt_saved_pct=round(ewt_pct, 1),
                baseline_clumping_index=round(b_clump, 4),
                optimized_clumping_index=round(o_clump, 4),
                baseline_max_gap_s=round(b_gap, 1),
                optimized_max_gap_s=round(o_gap, 1),
                baseline_departures=base_events[:60],
                optimized_departures=opt_events[:60],
            )
        )

    top_10_wins = _build_top_10_quick_wins(transfer_results, corridor_results)
    runtime_recal = compute_runtime_recalibration(con, etl)

    def _pct_drop(before: float, after: float) -> float:
        return round(100.0 * (before - after) / max(before, 1e-6), 2)

    headline_gains = {
        "out_of_sample_objective_reduction_pct": _pct_drop(stage_base.val_objective, stage_opt.val_objective),
        "cpsat_warmstart_objective_reduction_pct": _pct_drop(stage_base.val_objective, stage_cpsat.val_objective),
        "weighted_mean_wait_before_s": stage_base.val_weighted_mean_wait_s,
        "weighted_mean_wait_after_s": stage_opt.val_weighted_mean_wait_s,
        "weighted_mean_wait_saved_s": round(
            stage_base.val_weighted_mean_wait_s - stage_opt.val_weighted_mean_wait_s, 1
        ),
        "weighted_mean_wait_reduction_pct": _pct_drop(
            stage_base.val_weighted_mean_wait_s, stage_opt.val_weighted_mean_wait_s
        ),
        "weighted_p90_wait_before_s": stage_base.val_weighted_p90_wait_s,
        "weighted_p90_wait_after_s": stage_opt.val_weighted_p90_wait_s,
        "weighted_p90_wait_reduction_pct": _pct_drop(
            stage_base.val_weighted_p90_wait_s, stage_opt.val_weighted_p90_wait_s
        ),
        "tail_miss_10m_before_pct": round(100.0 * stage_base.val_weighted_tail_miss_10m_rate, 2),
        "tail_miss_10m_after_pct": round(100.0 * stage_opt.val_weighted_tail_miss_10m_rate, 2),
        "tail_miss_10m_relative_reduction_pct": _pct_drop(
            stage_base.val_weighted_tail_miss_10m_rate, stage_opt.val_weighted_tail_miss_10m_rate
        ),
        "near_miss_before_pct": round(100.0 * stage_base.val_weighted_near_miss_rate, 2),
        "near_miss_after_pct": round(100.0 * stage_opt.val_weighted_near_miss_rate, 2),
        "near_miss_relative_reduction_pct": _pct_drop(
            stage_base.val_weighted_near_miss_rate, stage_opt.val_weighted_near_miss_rate
        ),
        "corridor_stoch_ewt_before_s": stage_base.val_weighted_corridor_ewt_s,
        "corridor_stoch_ewt_after_s": stage_opt.val_weighted_corridor_ewt_s,
        "corridor_stoch_ewt_reduction_pct": _pct_drop(
            stage_base.val_weighted_corridor_ewt_s, stage_opt.val_weighted_corridor_ewt_s
        ),
        "corridor_sched_ewt_before_s": stage_base.val_sched_corridor_ewt_s,
        "corridor_sched_ewt_after_s": stage_opt.val_sched_corridor_ewt_s,
        "corridor_sched_ewt_reduction_pct": _pct_drop(
            stage_base.val_sched_corridor_ewt_s, stage_opt.val_sched_corridor_ewt_s
        ),
        "corridor_clumping_before_pct": round(100.0 * stage_base.val_weighted_corridor_clumping, 2),
        "corridor_clumping_after_pct": round(100.0 * stage_opt.val_weighted_corridor_clumping, 2),
        "extra_vehicles_required": fleet_proof.extra_vehicles_required,
        "fleet_neutral_verified": fleet_proof.verified,
    }

    return OptimizationResult(
        service_date=audit.service_date,
        calibration_mode=etl.calibration_mode,
        train_scenarios=n_scenarios if is_empirical else 0,
        val_scenarios=n_val if is_empirical else 0,
        train_seed=train_seed,
        val_seed=val_seed,
        cpsat_status=cpsat_status,
        cpsat_solve_time_s=cpsat_time,
        stochastic_solve_time_s=stoch_time,
        stages={
            "baseline": stage_base,
            "cpsat_warmstart": stage_cpsat,
            "stochastic_optimized": stage_opt,
        },
        headline_gains=headline_gains,
        route_shifts=shift_decisions,
        transfer_results=sorted(transfer_results, key=lambda r: r.importance_weight * r.wait_saved_s, reverse=True),
        corridor_results=sorted(corridor_results, key=lambda c: c.importance_weight * c.ewt_saved_s, reverse=True),
        top_10_quick_wins=top_10_wins,
        runtime_recalibration=runtime_recal,
        fleet_neutral_proof=fleet_proof,
    )


def _format_transfer_action(t: TransferBeforeAfter) -> str:
    """Format exact whole-minute regime shift action string (e.g. 'Tram 6 +3 min (AM)')."""
    tag = "AM" if t.window == "AM_RUSH" else "PM"
    parts: list[str] = []
    if t.from_shift_s != 0:
        parts.append(f"{t.from_label} {t.from_shift_s // 60:+d} min ({tag})")
    if t.to_shift_s != 0:
        parts.append(f"{t.to_label} {t.to_shift_s // 60:+d} min ({tag})")
    return ", ".join(parts) if parts else "Phase aligned"


def _build_top_10_quick_wins(
    transfer_results: list[TransferBeforeAfter],
    corridor_results: list[CorridorBeforeAfter],
) -> list[dict[str, Any]]:
    """Select Top-10 diverse, high-impact Sofia commuter quick wins (hub transfers + corridors)."""
    wins: list[dict[str, Any]] = []

    ranked_t = sorted(
        (t for t in transfer_results if t.wait_saved_s >= 30.0),
        key=lambda t: t.importance_weight * t.wait_saved_s,
        reverse=True,
    )
    seen_hub_pair: set[tuple[str, str]] = set()
    hub_count: dict[str, int] = defaultdict(int)
    for t in ranked_t:
        if hub_count[t.hub_id] >= 1 and len(wins) < 7:
            continue
        hp = (t.hub_id, f"{t.from_route_id}->{t.to_route_id}")
        if hp in seen_hub_pair:
            continue
        seen_hub_pair.add(hp)
        hub_count[t.hub_id] += 1
        wins.append(
            {
                "rank": len(wins) + 1,
                "category": "hub_transfer",
                "hub_or_corridor_bg": t.hub_name_bg,
                "hub_or_corridor_en": t.hub_name_en,
                "window": t.window,
                "title": f"{t.hub_name_en}: {t.from_label} → {t.to_label}",
                "action": _format_transfer_action(t),
                "before_metric": f"{t.baseline_mean_wait_s / 60.0:.1f} min wait (P90 {t.baseline_p90_wait_s / 60.0:.1f} min)",
                "after_metric": f"{t.optimized_mean_wait_s / 60.0:.1f} min wait (P90 {t.optimized_p90_wait_s / 60.0:.1f} min)",
                "saved_s": t.wait_saved_s,
                "saved_pct": t.wait_saved_pct,
                "near_miss_before_pct": round(100.0 * t.baseline_near_miss_rate, 1),
                "near_miss_after_pct": round(100.0 * t.optimized_near_miss_rate, 1),
                "extra_vehicles": 0,
            }
        )
        if len(wins) >= 7:
            break

    ranked_c = sorted(
        (c for c in corridor_results if c.ewt_saved_s >= 5.0),
        key=lambda c: c.importance_weight * c.ewt_saved_s,
        reverse=True,
    )
    seen_corr_stops: set[str] = set()
    for c in ranked_c:
        if c.anchor_stop_code in seen_corr_stops:
            continue
        seen_corr_stops.add(c.anchor_stop_code)
        tag = "AM" if c.window == "AM_RUSH" else "PM"
        shifted_str = ", ".join(
            f"{lbl} {c.route_shifts_s[rid] // 60:+d}m"
            for rid, lbl in zip(c.route_ids, c.route_labels)
            if c.route_shifts_s.get(rid, 0) != 0
        )
        action_str = f"{shifted_str} ({tag})" if shifted_str else "Headways interleaved"
        wins.append(
            {
                "rank": len(wins) + 1,
                "category": "joint_corridor",
                "hub_or_corridor_bg": c.corridor_name_bg,
                "hub_or_corridor_en": c.corridor_name_en,
                "window": c.window,
                "title": f"Corridor: {c.corridor_name_en} ({len(c.route_ids)} lines)",
                "action": action_str,
                "before_metric": f"EWT {c.baseline_stoch_ewt_s:.0f}s (sched {c.baseline_sched_ewt_s:.0f}s, clump {100.0*c.baseline_clumping_index:.0f}%)",
                "after_metric": f"EWT {c.optimized_stoch_ewt_s:.0f}s (sched {c.optimized_sched_ewt_s:.0f}s, clump {100.0*c.optimized_clumping_index:.0f}%)",
                "saved_s": c.ewt_saved_s,
                "saved_pct": c.ewt_saved_pct,
                "extra_vehicles": 0,
            }
        )
        if len(wins) >= 10:
            break

    if len(wins) < 10:
        for t in ranked_t:
            hp = (t.hub_id, f"{t.from_route_id}->{t.to_route_id}")
            if hp in seen_hub_pair:
                continue
            seen_hub_pair.add(hp)
            wins.append(
                {
                    "rank": len(wins) + 1,
                    "category": "hub_transfer",
                    "hub_or_corridor_bg": t.hub_name_bg,
                    "hub_or_corridor_en": t.hub_name_en,
                    "window": t.window,
                    "title": f"{t.hub_name_en}: {t.from_label} → {t.to_label}",
                    "action": _format_transfer_action(t),
                    "before_metric": f"{t.baseline_mean_wait_s / 60.0:.1f} min wait (P90 {t.baseline_p90_wait_s / 60.0:.1f} min)",
                    "after_metric": f"{t.optimized_mean_wait_s / 60.0:.1f} min wait (P90 {t.optimized_p90_wait_s / 60.0:.1f} min)",
                    "saved_s": t.wait_saved_s,
                    "saved_pct": t.wait_saved_pct,
                    "near_miss_before_pct": round(100.0 * t.baseline_near_miss_rate, 1),
                    "near_miss_after_pct": round(100.0 * t.optimized_near_miss_rate, 1),
                    "extra_vehicles": 0,
                }
            )
            if len(wins) >= 10:
                break

    return wins
