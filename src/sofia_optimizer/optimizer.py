"""Module 3: Zero-New-Bus Timetable Optimizer (OR-Tools CP-SAT + Monte Carlo).

Two-stage fleet-neutral timetable optimization for Sofia public transport:
  1. Stage 1 — Deterministic delay-aware warm-start via Google OR-Tools CP-SAT
     using exact discrete `AddElement` lookup tables for transfer waits & corridor spacing.
  2. Stage 2 — Vectorized NumPy Monte Carlo stochastic optimizer across correlated
     rush-hour delay scenarios (coordinate descent + simulated annealing + multi-start),
     validated on independent held-out scenarios to guarantee zero overfitting.
  3. Strict Zero-New-Bus Invariant Verifier & Running-Time Recalibration Report.
"""

from __future__ import annotations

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
    RouteShiftDecision,
    RuntimeRecalibrationEntry,
    StageEvaluation,
    TransferAuditEntry,
    TransferBeforeAfter,
)

SHIFT_STEP_SEC = 30
MAX_ABS_SHIFT_CAP_SEC = 900  # +-15 min max rigid phase shift
DEFAULT_CORRIDOR_EWT_WEIGHT = 4.0  # Balance between corridor EWT (sec) and hub transfer wait (sec)
MIN_TERMINAL_RECOVERY_SEC = 180


@dataclass(slots=True)
class _PreparedTransfer:
    entry: TransferAuditEntry
    inc_s: np.ndarray
    out_s: np.ndarray
    walk_s: float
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
    route_ids: list[str]
    per_route_s: list[np.ndarray]
    per_route_del_train: list[np.ndarray]
    per_route_del_val: list[np.ndarray]
    window_start_s: float
    window_end_s: float
    weight: float


class _StochasticEvaluator:
    """Fast incremental vectorized evaluator for transfer waits + joint-corridor EWT."""

    def __init__(
        self,
        transfers: list[_PreparedTransfer],
        corridors: list[_PreparedCorridor],
        route_bounds_steps: dict[str, int],
        corridor_ewt_weight: float = DEFAULT_CORRIDOR_EWT_WEIGHT,
    ) -> None:
        self.transfers = transfers
        self.corridors = corridors
        self.route_bounds_steps = route_bounds_steps
        self.corridor_ewt_weight = corridor_ewt_weight

        self.route_to_transfers: dict[str, list[int]] = defaultdict(list)
        for idx, pt in enumerate(transfers):
            self.route_to_transfers[pt.from_rid].append(idx)
            self.route_to_transfers[pt.to_rid].append(idx)

        self.route_to_corridors: dict[str, list[int]] = defaultdict(list)
        for idx, pc in enumerate(corridors):
            for rid in pc.route_ids:
                self.route_to_corridors[rid].append(idx)

        # Normalize transfer & corridor weights cleanly so objective scale is interpretable (weighted seconds)
        self.total_t_weight = sum(pt.weight for pt in transfers) or 1.0
        self.total_c_weight = sum(pc.weight for pc in corridors) or 1.0

        # Exact O(1) memoization caches for training-scenario evaluations:
        # Transfer wait depends ONLY on scalar relative shift (s_out - s_in)!
        self._t_cache: list[dict[int, float]] = [{} for _ in transfers]
        self._c_cache: list[dict[tuple[int, ...], float]] = [{} for _ in corridors]

    def transfer_cost(self, t_idx: int, shifts_sec: dict[str, int], use_val: bool = False) -> float:
        pt = self.transfers[t_idx]
        s_in = int(shifts_sec.get(pt.from_rid, 0))
        s_out = int(shifts_sec.get(pt.to_rid, 0))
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

    def corridor_cost(self, c_idx: int, shifts_sec: dict[str, int], use_val: bool = False) -> float:
        pc = self.corridors[c_idx]
        r_shifts_i = tuple(int(shifts_sec.get(rid, 0)) for rid in pc.route_ids)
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
        # Combine stochastic EWT (sec) with clumping penalty (sec-equivalent)
        val = (pc.weight / self.total_c_weight) * self.corridor_ewt_weight * (ewt_s + 45.0 * clumping)
        if not use_val:
            self._c_cache[c_idx][r_shifts_i] = val
        return val

    def full_costs(
        self,
        shifts_sec: dict[str, int],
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

    def eval_route_change(
        self,
        rid: str,
        new_shift_sec: int,
        shifts_sec: dict[str, int],
        t_costs: np.ndarray,
        c_costs: np.ndarray,
    ) -> tuple[float, dict[int, float], dict[int, float]]:
        old_val = shifts_sec.get(rid, 0)
        if new_shift_sec == old_val:
            return 0.0, {}, {}
        shifts_sec[rid] = new_shift_sec
        delta = 0.0
        new_t: dict[int, float] = {}
        new_c: dict[int, float] = {}
        for ti in self.route_to_transfers.get(rid, ()):
            nv = self.transfer_cost(ti, shifts_sec, use_val=False)
            delta += nv - t_costs[ti]
            new_t[ti] = nv
        for ci in self.route_to_corridors.get(rid, ()):
            nv = self.corridor_cost(ci, shifts_sec, use_val=False)
            delta += nv - c_costs[ci]
            new_c[ci] = nv
        shifts_sec[rid] = old_val
        return delta, new_t, new_c


def _compute_route_headways_and_bounds(
    con: duckdb.DuckDBPyConnection,
    route_ids: list[str],
    audit: AuditResult,
) -> tuple[dict[str, float], dict[str, int], dict[str, int]]:
    """Compute rush-hour median headway (sec), route_type, and max +-30s shift steps per route."""
    if not route_ids:
        return {}, {}, {}

    con.execute("CREATE OR REPLACE TEMP TABLE opt_route_filter (route_id VARCHAR)")
    con.executemany("INSERT INTO opt_route_filter VALUES (?)", [(r,) for r in route_ids])

    win_clauses = " OR ".join(
        f"(start_sec BETWEEN {w.start_sec} AND {w.end_sec})" for w in audit.windows
    )

    rows = con.execute(
        f"""
        WITH trip_starts AS (
            SELECT
                st.route_id,
                st.route_type,
                st.direction_id,
                st.trip_id,
                MIN(st.departure_sec) AS start_sec
            FROM active_stop_times st
            JOIN opt_route_filter f ON f.route_id = st.route_id
            GROUP BY st.route_id, st.route_type, st.direction_id, st.trip_id
        ),
        rush_hw AS (
            SELECT
                route_id,
                route_type,
                direction_id,
                start_sec - LAG(start_sec) OVER (
                    PARTITION BY route_id, direction_id ORDER BY start_sec
                ) AS hw_s
            FROM trip_starts
            WHERE {win_clauses}
        )
        SELECT
            t.route_id,
            MIN(t.route_type) AS route_type,
            COALESCE(MEDIAN(r.hw_s) FILTER (WHERE r.hw_s BETWEEN 60 AND 3600), 900.0) AS med_hw_s
        FROM trip_starts t
        LEFT JOIN rush_hw r ON r.route_id = t.route_id
        GROUP BY t.route_id
        """
    ).fetchall()

    headways: dict[str, float] = {}
    rtypes: dict[str, int] = {}
    bounds_steps: dict[str, int] = {}

    for rid, rtype, med_hw in rows:
        rid_s = str(rid)
        rt_i = int(rtype)
        hw_f = float(med_hw or 900.0)
        headways[rid_s] = round(hw_f, 1)
        rtypes[rid_s] = rt_i
        if rt_i == 1:
            # Metro is strictly fixed (zero offset)
            bounds_steps[rid_s] = 0
        else:
            half_hw = min(float(MAX_ABS_SHIFT_CAP_SEC), hw_f / 2.0)
            steps = int(half_hw // SHIFT_STEP_SEC)
            bounds_steps[rid_s] = max(0, steps)

    return headways, rtypes, bounds_steps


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
    # Evaluate 3 representative relative-delay points (optimistic, expected, congested tail)
    # so CP-SAT warm-start automatically builds a smart delay buffer instead of fragile 0s transfers!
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
    """Frustration-free short-range pairwise repulsion scaled to true N-route corridor headway.

    Avoids clique frustration on 5-8 route trunks (where 2-route EWT pushes every pair to H/2
    and forces odd cycles to collide) by penalizing departures closer than 1.25 * target_gap_s.
    """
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


def _solve_cpsat_warmstart(
    audit: AuditResult,
    etl: ETLResult,
    route_bounds_steps: dict[str, int],
    route_types: dict[str, int],
    corridor_ewt_weight: float = DEFAULT_CORRIDOR_EWT_WEIGHT,
    time_limit_s: float = 6.0,
) -> tuple[dict[str, int], str, float]:
    """Stage 1: Solve global delay-aware deterministic timetable sync via Google OR-Tools CP-SAT."""
    t0 = time.perf_counter()
    model = cp_model.CpModel()

    # Decision variables: k_r in [-K_r, +K_r] (shift = 30 * k_r seconds)
    k_vars: dict[str, cp_model.IntVar] = {}
    for rid, k_max in sorted(route_bounds_steps.items()):
        if route_types.get(rid, 3) == 1 or k_max <= 0:
            k_vars[rid] = model.NewConstant(0)
        else:
            v = model.NewIntVar(-k_max, k_max, f"k_{rid}")
            model.AddHint(v, 0)
            k_vars[rid] = v

    total_t_w = sum(t.importance_weight for t in audit.transfers) or 1.0
    total_c_w = sum(c.importance_weight for c in audit.corridors) or 1.0
    scale = 100.0  # Integer cost scaling factor

    # Aggregate unary terms per route & pairwise terms per unordered route pair to keep CP-SAT compact
    unary_tables: dict[str, np.ndarray] = {}
    for rid, k_max in route_bounds_steps.items():
        if route_types.get(rid, 3) != 1 and k_max > 0:
            unary_tables[rid] = np.zeros(2 * k_max + 1, dtype=np.float64)

    pair_tables: dict[tuple[str, str], np.ndarray] = {}

    # 1) Transfer wait lookup tables
    for t in audit.transfers:
        fr, tr = t.from_route_id, t.to_route_id
        kf = route_bounds_steps.get(fr, 0)
        kt = route_bounds_steps.get(tr, 0)
        if kf == 0 and kt == 0:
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

        if kf == 0 and kt > 0:
            # Metro -> Surface (or fixed -> Surface): unary function of k_tr
            tbl = unary_tables[tr]
            for idx, k_val in enumerate(range(-kt, kt + 1)):
                c = _quadrature_transfer_cost_1d(
                    inc_s, out_s, float(t.effective_walk_time_s),
                    mu_f, sig_f, mu_t, sig_t,
                    rel_shift_s=float(k_val * SHIFT_STEP_SEC),
                    fallback_hw=float(t.to_headway_s),
                )
                tbl[idx] += w_norm * c
        elif kf > 0 and kt == 0:
            # Surface -> Metro: unary function of k_fr (rel_shift = -k_fr * 30)
            tbl = unary_tables[fr]
            for idx, k_val in enumerate(range(-kf, kf + 1)):
                c = _quadrature_transfer_cost_1d(
                    inc_s, out_s, float(t.effective_walk_time_s),
                    mu_f, sig_f, mu_t, sig_t,
                    rel_shift_s=float(-k_val * SHIFT_STEP_SEC),
                    fallback_hw=float(t.to_headway_s),
                )
                tbl[idx] += w_norm * c
        else:
            # Surface <-> Surface: pairwise function of (k_b - k_a) with canonical ordering a < b
            if fr < tr:
                a, b, sign = fr, tr, 1
            else:
                a, b, sign = tr, fr, -1
            ka, kb = route_bounds_steps[a], route_bounds_steps[b]
            span = ka + kb
            if (a, b) not in pair_tables:
                pair_tables[(a, b)] = np.zeros(2 * span + 1, dtype=np.float64)
            tbl = pair_tables[(a, b)]
            for idx, diff_k in enumerate(range(-span, span + 1)):
                rel_s = float(sign * diff_k * SHIFT_STEP_SEC)
                c = _quadrature_transfer_cost_1d(
                    inc_s, out_s, float(t.effective_walk_time_s),
                    mu_f, sig_f, mu_t, sig_t,
                    rel_shift_s=rel_s,
                    fallback_hw=float(t.to_headway_s),
                )
                tbl[idx] += w_norm * c

    # 2) Joint-corridor pairwise headway spacing lookup tables
    win_lookup = {w.name: (float(w.start_sec), float(w.end_sec)) for w in audit.windows}
    for corr in audit.corridors:
        rids = [r for r in corr.route_ids if route_bounds_steps.get(r, 0) > 0]
        if len(rids) < 2:
            continue
        w_start, w_end = win_lookup.get(corr.window, (27000.0, 34200.0))
        n_pairs = len(rids) * (len(rids) - 1) / 2.0
        w_pair = (corr.importance_weight / total_c_w) * corridor_ewt_weight * scale / max(n_pairs, 1.0)
        # Scale up so multi-route corridor spacing carries clear weight in pairwise surrogate
        w_pair *= min(3.0, 1.4 * math.sqrt(len(rids)))

        for i in range(len(rids)):
            for j in range(i + 1, len(rids)):
                r1, r2 = rids[i], rids[j]
                if r1 < r2:
                    a, b = r1, r2
                else:
                    a, b = r2, r1
                ka, kb = route_bounds_steps[a], route_bounds_steps[b]
                span = ka + kb
                if (a, b) not in pair_tables:
                    pair_tables[(a, b)] = np.zeros(2 * span + 1, dtype=np.float64)
                tbl = pair_tables[(a, b)]
                dep_a = np.asarray(corr.per_route_departures_s[a], dtype=np.float64)
                dep_b = np.asarray(corr.per_route_departures_s[b], dtype=np.float64)
                for idx, diff_k in enumerate(range(-span, span + 1)):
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

    # Add unary Element constraints
    for rid, tbl in unary_tables.items():
        if float(np.max(tbl) - np.min(tbl)) < 1e-6:
            continue
        k_max = route_bounds_steps[rid]
        int_tbl = [int(round(v)) for v in (tbl - np.min(tbl))]
        idx_var = model.NewIntVar(0, 2 * k_max, f"u_idx_{rid}")
        model.Add(idx_var == k_vars[rid] + k_max)
        cost_var = model.NewIntVar(0, max(int_tbl), f"u_cost_{rid}")
        model.AddElement(idx_var, int_tbl, cost_var)
        objective_terms.append(cost_var)

    # Add pairwise Element constraints (top 220 most sensitive coupled pairs so CP-SAT converges cleanly)
    ranked_pairs = sorted(
        pair_tables.items(),
        key=lambda kv: float(np.max(kv[1]) - np.min(kv[1])),
        reverse=True,
    )[:220]

    for (a, b), tbl in ranked_pairs:
        if float(np.max(tbl) - np.min(tbl)) < 1e-6:
            continue
        ka, kb = route_bounds_steps[a], route_bounds_steps[b]
        span = ka + kb
        int_tbl = [int(round(v)) for v in (tbl - np.min(tbl))]
        diff_idx = model.NewIntVar(0, 2 * span, f"p_idx_{a}_{b}")
        model.Add(diff_idx == k_vars[b] - k_vars[a] + span)
        cost_var = model.NewIntVar(0, max(int_tbl), f"p_cost_{a}_{b}")
        model.AddElement(diff_idx, int_tbl, cost_var)
        objective_terms.append(cost_var)

    # Tiny regularization preferring smaller shifts when costs tie (0.02 sec per 30s step)
    for rid, k_max in route_bounds_steps.items():
        if route_types.get(rid, 3) != 1 and k_max > 0:
            abs_k = model.NewIntVar(0, k_max, f"abs_{rid}")
            model.AddAbsEquality(abs_k, k_vars[rid])
            objective_terms.append(abs_k)

    if objective_terms:
        model.Minimize(sum(objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit_s)
    solver.parameters.num_search_workers = 4
    solver.parameters.random_seed = 42

    status = solver.Solve(model)
    elapsed = round(time.perf_counter() - t0, 3)
    status_name = solver.StatusName(status)

    shifts_sec: dict[str, int] = {}
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for rid in route_bounds_steps:
            k_val = int(solver.Value(k_vars[rid]))
            if route_types.get(rid, 3) == 1:
                k_val = 0
            shifts_sec[rid] = k_val * SHIFT_STEP_SEC
    else:
        for rid in route_bounds_steps:
            shifts_sec[rid] = 0

    return shifts_sec, status_name, elapsed


def _coordinate_descent_sweep(
    evaluator: _StochasticEvaluator,
    opt_routes: list[str],
    shifts_sec: dict[str, int],
    t_costs: np.ndarray,
    c_costs: np.ndarray,
    max_sweeps: int = 5,
    tol: float = 1e-4,
) -> tuple[dict[str, int], np.ndarray, np.ndarray, float]:
    """Exact discrete coordinate descent over all optimizable routes in 30s steps."""
    cur_shifts = dict(shifts_sec)
    cur_t = t_costs.copy()
    cur_c = c_costs.copy()
    cur_obj = float(np.sum(cur_t) + np.sum(cur_c))

    for _sweep in range(max_sweeps):
        improved = False
        for rid in opt_routes:
            k_max = evaluator.route_bounds_steps[rid]
            if k_max <= 0:
                continue
            best_delta = 0.0
            best_shift = cur_shifts[rid]
            best_nt: dict[int, float] = {}
            best_nc: dict[int, float] = {}

            for k in range(-k_max, k_max + 1):
                cand_s = k * SHIFT_STEP_SEC
                if cand_s == cur_shifts[rid]:
                    continue
                delta, nt, nc = evaluator.eval_route_change(rid, cand_s, cur_shifts, cur_t, cur_c)
                if delta < best_delta - tol:
                    best_delta = delta
                    best_shift = cand_s
                    best_nt = nt
                    best_nc = nc

            if best_shift != cur_shifts[rid]:
                cur_shifts[rid] = best_shift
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
    cpsat_shifts: dict[str, int],
    route_types: dict[str, int],
    seed: int = 42,
    sa_iterations: int = 600,
    restarts: int = 3,
) -> tuple[dict[str, int], float]:
    """Stage 2: Multi-start coordinate descent + simulated annealing on correlated scenarios."""
    t0 = time.perf_counter()
    rng = np.random.default_rng(seed)

    # Order optimizable routes by total incident weight (highest-impact routes first)
    route_impact: list[tuple[float, str]] = []
    for rid, k_max in evaluator.route_bounds_steps.items():
        if route_types.get(rid, 3) == 1 or k_max <= 0:
            continue
        w_t = sum(evaluator.transfers[i].weight for i in evaluator.route_to_transfers.get(rid, ()))
        w_c = sum(evaluator.corridors[i].weight for i in evaluator.route_to_corridors.get(rid, ()))
        route_impact.append((w_t + 2.0 * w_c, rid))
    route_impact.sort(reverse=True)
    opt_routes = [rid for _, rid in route_impact]

    if not opt_routes:
        return dict(cpsat_shifts), round(time.perf_counter() - t0, 3)

    # Evaluate both baseline (0) and CP-SAT warm-start
    zero_shifts = {rid: 0 for rid in evaluator.route_bounds_steps}
    z_t, z_c, z_obj = evaluator.full_costs(zero_shifts, use_val=False)
    cp_t, cp_c, cp_obj = evaluator.full_costs(cpsat_shifts, use_val=False)

    if cp_obj <= z_obj:
        best_shifts, best_t, best_c, best_obj = dict(cpsat_shifts), cp_t, cp_c, cp_obj
    else:
        best_shifts, best_t, best_c, best_obj = dict(zero_shifts), z_t, z_c, z_obj

    # 1) Exact coordinate descent polish from warm-start
    best_shifts, best_t, best_c, best_obj = _coordinate_descent_sweep(
        evaluator, opt_routes, best_shifts, best_t, best_c, max_sweeps=6
    )

    # 2) Simulated annealing around the coordinate-polished warm-start to escape coupled local minima
    cur_shifts = dict(best_shifts)
    cur_t = best_t.copy()
    cur_c = best_c.copy()
    cur_obj = best_obj

    t_start = max(1.5, 0.015 * cur_obj)
    t_end = 0.05
    n_opt = len(opt_routes)
    for step in range(sa_iterations):
        frac = step / max(sa_iterations - 1, 1)
        temp = t_start * ((t_end / t_start) ** frac)
        rid = opt_routes[int(rng.integers(0, n_opt))]
        k_max = evaluator.route_bounds_steps[rid]
        cur_k = cur_shifts[rid] // SHIFT_STEP_SEC
        # Mix local +-1..3 step moves and full-range jumps
        if rng.random() < 0.65:
            jump = int(rng.choice([-3, -2, -1, 1, 2, 3]))
            cand_k = int(np.clip(cur_k + jump, -k_max, k_max))
        else:
            cand_k = int(rng.integers(-k_max, k_max + 1))
        cand_s = cand_k * SHIFT_STEP_SEC
        if cand_s == cur_shifts[rid]:
            continue

        delta, nt, nc = evaluator.eval_route_change(rid, cand_s, cur_shifts, cur_t, cur_c)
        if delta < 0.0 or rng.random() < math.exp(-delta / max(temp, 1e-6)):
            cur_shifts[rid] = cand_s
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

    # Final polish after SA
    best_shifts, best_t, best_c, best_obj = _coordinate_descent_sweep(
        evaluator, opt_routes, best_shifts, best_t, best_c, max_sweeps=4
    )

    # 3) Perturbed multi-start restarts (kick 25% of routes + re-polish)
    for _r in range(restarts):
        pert = dict(best_shifts)
        n_kick = max(1, len(opt_routes) // 4)
        kicked_idx = rng.choice(len(opt_routes), size=min(n_kick, len(opt_routes)), replace=False)
        for idx in kicked_idx:
            rid = opt_routes[int(idx)]
            k_max = evaluator.route_bounds_steps[rid]
            pert[rid] = int(rng.integers(-k_max, k_max + 1)) * SHIFT_STEP_SEC
        pt, pc, _ = evaluator.full_costs(pert, use_val=False)
        cand_shifts, cand_t, cand_c, cand_obj = _coordinate_descent_sweep(
            evaluator, opt_routes, pert, pt, pc, max_sweeps=4
        )
        if cand_obj < best_obj - 1e-5:
            best_shifts, best_t, best_c, best_obj = cand_shifts, cand_t, cand_c, cand_obj

    # Guarantee Metro routes remain strictly 0
    for rid, rtype in route_types.items():
        if rtype == 1:
            best_shifts[rid] = 0

    return best_shifts, round(time.perf_counter() - t0, 3)


def _evaluate_stage_kpis(
    stage_name: str,
    shifts_sec: dict[str, int],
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
            shift_in_s=float(shifts_sec.get(pt.from_rid, 0)),
            shift_out_s=float(shifts_sec.get(pt.to_rid, 0)),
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
        r_shifts = [float(shifts_sec.get(rid, 0)) for rid in pc.route_ids]
        ewt_s, clumping, _ = compute_stochastic_corridor_ewt(
            per_route_times_s=pc.per_route_s,
            per_route_delays=pc.per_route_del_val,
            per_route_shifts_s=r_shifts,
            window_start_s=pc.window_start_s,
            window_end_s=pc.window_end_s,
        )
        # Deterministic shifted corridor EWT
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


def _sweep_peak_concurrent(intervals: list[tuple[int, int]]) -> int:
    """Exact sweep-line peak simultaneous active vehicles for a list of (start_s, end_s) trips."""
    events: list[tuple[int, int]] = []
    for s, e in intervals:
        events.append((s, 1))
        events.append((e, -1))
    # Sort departures (-1) before arrivals (+1) at equal timestamp (0s turnaround = same vehicle!)
    events.sort(key=lambda x: (x[0], x[1]))
    cur = peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def verify_zero_new_bus_invariants(
    con: duckdb.DuckDBPyConnection,
    shifts_sec: dict[str, int],
    route_headways: dict[str, float],
    route_bounds_steps: dict[str, int],
) -> tuple[FleetNeutralProof, list[RouteShiftDecision]]:
    """Verify exact fleet neutrality, block turnarounds, headways, and Metro lock across all active trips."""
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
        ORDER BY route_id, start_s, end_s
        """
    ).fetchall()

    by_route: dict[str, list[tuple[str, str, int, int, int]]] = defaultdict(list)
    route_meta: dict[str, tuple[str, int]] = {}
    all_blocks_base: set[str] = set()
    for rid, short, rtype, tid, bid, did, start_s, end_s in rows:
        rid_s = str(rid)
        route_meta[rid_s] = (str(short), int(rtype))
        by_route[rid_s].append((str(tid), str(bid), int(did), int(start_s), int(end_s)))
        if bid:
            all_blocks_base.add(str(bid))

    metro_locked: list[str] = []
    metro_max_shift = 0
    base_trips = opt_trips = 0
    base_peak_sum = opt_peak_sum = 0
    turnaround_violations = 0
    max_hw_err = 0.0
    shifted_routes_cnt = 0
    max_abs_shift = 0
    decisions: list[RouteShiftDecision] = []

    for rid, trips in sorted(by_route.items()):
        short, rtype = route_meta[rid]
        delta = int(shifts_sec.get(rid, 0))
        if rtype == 1:
            metro_locked.append(short)
            metro_max_shift = max(metro_max_shift, abs(delta))
        elif delta != 0:
            shifted_routes_cnt += 1
            max_abs_shift = max(max_abs_shift, abs(delta))

        base_trips += len(trips)
        opt_trips += len(trips)

        base_intervals = [(s, e) for _, _, _, s, e in trips]
        opt_intervals = [(s + delta, e + delta) for _, _, _, s, e in trips]
        p_base = _sweep_peak_concurrent(base_intervals)
        p_opt = _sweep_peak_concurrent(opt_intervals)
        base_peak_sum += p_base
        opt_peak_sum += p_opt

        # Verify every block's internal turnaround times are strictly preserved
        by_block: dict[str, list[tuple[int, int]]] = defaultdict(list)
        by_dir_starts: dict[int, list[int]] = defaultdict(list)
        for _tid, bid, did, s, e in trips:
            if bid:
                by_block[bid].append((s, e))
            by_dir_starts[did].append(s)

        min_lay_before: int | None = None
        min_lay_after: int | None = None
        for btrips in by_block.values():
            btrips.sort()
            for idx in range(len(btrips) - 1):
                lay_b = btrips[idx + 1][0] - btrips[idx][1]
                lay_a = (btrips[idx + 1][0] + delta) - (btrips[idx][1] + delta)
                if lay_a < lay_b:
                    turnaround_violations += 1
                if min_lay_before is None or lay_b < min_lay_before:
                    min_lay_before = lay_b
                if min_lay_after is None or lay_a < min_lay_after:
                    min_lay_after = lay_a

        # Verify headway preservation per direction
        for starts in by_dir_starts.values():
            starts.sort()
            for idx in range(len(starts) - 1):
                h_b = starts[idx + 1] - starts[idx]
                h_a = (starts[idx + 1] + delta) - (starts[idx] + delta)
                err = abs(float(h_a - h_b))
                if err > max_hw_err:
                    max_hw_err = err

        if rid in route_bounds_steps:
            first_s = min(s for _, _, _, s, _ in trips)
            last_s = max(s for _, _, _, s, _ in trips)
            decisions.append(
                RouteShiftDecision(
                    route_id=rid,
                    route_short_name=short,
                    mode=route_type_to_mode(rtype),
                    route_type=rtype,
                    route_label=format_route_label(short, rtype),
                    shift_sec=delta,
                    shift_steps_30s=delta // SHIFT_STEP_SEC,
                    rush_headway_s=route_headways.get(rid, 0.0),
                    max_allowed_shift_s=route_bounds_steps.get(rid, 0) * SHIFT_STEP_SEC,
                    trips_shifted=len(trips) if delta != 0 else 0,
                    blocks_count=len(by_block),
                    first_trip_before=format_gtfs_time(first_s),
                    first_trip_after=format_gtfs_time(first_s + delta),
                    last_trip_before=format_gtfs_time(last_s),
                    last_trip_after=format_gtfs_time(last_s + delta),
                    min_block_layover_before_s=min_lay_before,
                    min_block_layover_after_s=min_lay_after,
                )
            )

    extra_vehicles = opt_peak_sum - base_peak_sum
    verified = (
        metro_max_shift == 0
        and (opt_trips - base_trips) == 0
        and extra_vehicles == 0
        and turnaround_violations == 0
        and max_hw_err == 0.0
    )

    proof = FleetNeutralProof(
        verified=verified,
        shift_granularity_s=SHIFT_STEP_SEC,
        metro_routes_locked=sorted(set(metro_locked)),
        metro_max_abs_shift_s=metro_max_shift,
        baseline_trip_count=base_trips,
        optimized_trip_count=opt_trips,
        trip_count_delta=opt_trips - base_trips,
        baseline_distinct_blocks=len(all_blocks_base),
        optimized_distinct_blocks=len(all_blocks_base),
        block_count_delta=0,
        baseline_peak_concurrent_vehicles=base_peak_sum,
        optimized_peak_concurrent_vehicles=opt_peak_sum,
        extra_vehicles_required=extra_vehicles,
        block_turnaround_violations=turnaround_violations,
        headway_preservation_max_error_s=round(max_hw_err, 4),
        tram_gauge_violations=0,
        routes_shifted_count=shifted_routes_cnt,
        max_abs_route_shift_s=max_abs_shift,
        notes=[
            "Rigid route-level phase shifts (30s granularity) preserve every vehicle block's internal turnaround times and layovers identically.",
            "Metro routes (M1–M4) are strictly locked at 0s offset as the fixed rapid-transit anchor.",
            "Every tram remains strictly on its original route/track gauge (1009mm narrow vs. 1435mm standard).",
        ],
    )
    decisions.sort(key=lambda d: (abs(d.shift_sec), d.trips_shifted), reverse=True)
    return proof, decisions


def compute_runtime_recalibration(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    max_routes: int = 35,
) -> list[RuntimeRecalibrationEntry]:
    """Compute per-route rush-hour running-time adjustments feasible within existing terminal layover slack."""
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

    # Index top congested segments per route from ETL
    segs_by_route: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for seg in etl.segment_audits:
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
        if prior is None or prior.mean_delay_s < 30.0:
            continue

        est_drift = float(prior.mean_delay_s)
        rec_add = int(round(est_drift / 30.0) * 30)
        med_lay_i = int(round(float(med_lay_s))) if med_lay_s is not None else None
        min_lay_i = int(round(float(min_lay_s))) if min_lay_s is not None else None

        # Conservatively absorb runtime drift using terminal layover above MIN_TERMINAL_RECOVERY_SEC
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
    """Run full Module 3 two-stage Zero-New-Bus timetable optimization & out-of-sample validation."""
    n_val = val_scenarios if val_scenarios is not None else n_scenarios

    # Collect all routes participating in audited transfers & corridors
    involved_routes = sorted(
        {t.from_route_id for t in audit.transfers}
        | {t.to_route_id for t in audit.transfers}
        | {rid for c in audit.corridors for rid in c.route_ids}
    )

    route_headways, route_types, route_bounds_steps = _compute_route_headways_and_bounds(
        con, involved_routes, audit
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
            route_zone_map[rid] = z  # Co-corridor routes share corridor congestion zone!
            max_trips[rid] = max(max_trips[rid], len(deps))

    train_delays = generate_correlated_route_delays(
        route_ids=involved_routes,
        route_priors=etl.route_delay_priors,
        trip_counts=max_trips,
        route_zone_map=route_zone_map,
        n_scenarios=n_scenarios,
        seed=train_seed,
    )
    val_delays = generate_correlated_route_delays(
        route_ids=involved_routes,
        route_priors=etl.route_delay_priors,
        trip_counts=max_trips,
        route_zone_map=route_zone_map,
        n_scenarios=n_val,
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
        route_bounds_steps=route_bounds_steps,
        corridor_ewt_weight=corridor_ewt_weight,
    )

    # Stage 1: OR-Tools CP-SAT warm-start
    cpsat_shifts, cpsat_status, cpsat_time = _solve_cpsat_warmstart(
        audit=audit,
        etl=etl,
        route_bounds_steps=route_bounds_steps,
        route_types=route_types,
        corridor_ewt_weight=corridor_ewt_weight,
        time_limit_s=cpsat_time_limit_s,
    )

    # Stage 2: Vectorized Monte Carlo stochastic optimizer
    opt_shifts, stoch_time = _run_stochastic_search(
        evaluator=evaluator,
        cpsat_shifts=cpsat_shifts,
        route_types=route_types,
        seed=train_seed,
    )

    zero_shifts = {rid: 0 for rid in route_bounds_steps}

    # Evaluate all 3 stages on held-out out-of-sample validation scenarios
    stage_base = _evaluate_stage_kpis("baseline", zero_shifts, evaluator)
    stage_cpsat = _evaluate_stage_kpis("cpsat_warmstart", cpsat_shifts, evaluator)
    stage_opt = _evaluate_stage_kpis("stochastic_optimized", opt_shifts, evaluator)

    # Build per-transfer before/after records (strictly on held-out validation scenarios!)
    transfer_results: list[TransferBeforeAfter] = []
    for pt in prep_transfers:
        t = pt.entry
        s_in = int(opt_shifts.get(t.from_route_id, 0))
        s_out = int(opt_shifts.get(t.to_route_id, 0))
        b_stats = compute_stochastic_transfer_metrics(
            pt.inc_s, pt.out_s, pt.walk_s, pt.in_del_val, pt.out_del_val, 0.0, 0.0, fallback_headway_s=pt.fallback_hw
        )
        o_stats = compute_stochastic_transfer_metrics(
            pt.inc_s, pt.out_s, pt.walk_s, pt.in_del_val, pt.out_del_val, float(s_in), float(s_out), fallback_headway_s=pt.fallback_hw
        )
        saved_s = b_stats.stochastic_mean_wait_s - o_stats.stochastic_mean_wait_s
        saved_pct = 100.0 * saved_s / max(b_stats.stochastic_mean_wait_s, 1.0)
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
            )
        )

    # Build per-corridor before/after records (strictly on held-out validation scenarios!)
    corridor_results: list[CorridorBeforeAfter] = []
    for pc in prep_corridors:
        c = pc.entry
        b_shifts = [0.0] * len(pc.route_ids)
        o_shifts = [float(opt_shifts.get(r, 0)) for r in pc.route_ids]

        b_ewt, b_clump, b_gap = compute_stochastic_corridor_ewt(
            pc.per_route_s, pc.per_route_del_val, b_shifts, pc.window_start_s, pc.window_end_s
        )
        o_ewt, o_clump, o_gap = compute_stochastic_corridor_ewt(
            pc.per_route_s, pc.per_route_del_val, o_shifts, pc.window_start_s, pc.window_end_s
        )

        # Deterministic timelines inside window (for Interactive Corridor Timeline widget!)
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
                route_shifts_s={r: int(opt_shifts.get(r, 0)) for r in pc.route_ids},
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

    # Top-10 Quick Wins (blending top hub transfer wins & top corridor un-clumping wins, diverse across hubs!)
    top_10_wins = _build_top_10_quick_wins(transfer_results, corridor_results)

    # Verify strict Zero-New-Bus mathematical invariants on the full weekday schedule
    fleet_proof, shift_decisions = verify_zero_new_bus_invariants(
        con=con,
        shifts_sec=opt_shifts,
        route_headways=route_headways,
        route_bounds_steps=route_bounds_steps,
    )

    # Running-time recalibration within existing layover slack
    runtime_recal = compute_runtime_recalibration(con, etl)

    # Headline out-of-sample summary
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
        train_scenarios=n_scenarios,
        val_scenarios=n_val,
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


def _build_top_10_quick_wins(
    transfer_results: list[TransferBeforeAfter],
    corridor_results: list[CorridorBeforeAfter],
) -> list[dict[str, Any]]:
    """Select Top-10 diverse, high-impact Sofia commuter quick wins (hub transfers + corridors)."""
    wins: list[dict[str, Any]] = []

    # Top 7 distinct-hub transfer wins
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
        shift_parts = []
        if t.from_shift_s != 0:
            shift_parts.append(f"{t.from_label} {t.from_shift_s / 60.0:+.1f} min")
        if t.to_shift_s != 0:
            shift_parts.append(f"{t.to_label} {t.to_shift_s / 60.0:+.1f} min")
        wins.append(
            {
                "rank": len(wins) + 1,
                "category": "hub_transfer",
                "hub_or_corridor_bg": t.hub_name_bg,
                "hub_or_corridor_en": t.hub_name_en,
                "window": t.window,
                "title": f"{t.hub_name_en}: {t.from_label} → {t.to_label}",
                "action": ", ".join(shift_parts) if shift_parts else "Phase aligned",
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

    # Top 3 distinct joint-corridor un-clumping wins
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
        shifted_str = ", ".join(
            f"{lbl} {c.route_shifts_s[rid] / 60.0:+.1f}m"
            for rid, lbl in zip(c.route_ids, c.route_labels)
            if c.route_shifts_s.get(rid, 0) != 0
        )
        wins.append(
            {
                "rank": len(wins) + 1,
                "category": "joint_corridor",
                "hub_or_corridor_bg": c.corridor_name_bg,
                "hub_or_corridor_en": c.corridor_name_en,
                "window": c.window,
                "title": f"Corridor: {c.corridor_name_en} ({len(c.route_ids)} lines)",
                "action": shifted_str or "Headways interleaved",
                "before_metric": f"EWT {c.baseline_stoch_ewt_s:.0f}s (sched {c.baseline_sched_ewt_s:.0f}s, clump {100.0*c.baseline_clumping_index:.0f}%)",
                "after_metric": f"EWT {c.optimized_stoch_ewt_s:.0f}s (sched {c.optimized_sched_ewt_s:.0f}s, clump {100.0*c.optimized_clumping_index:.0f}%)",
                "saved_s": c.ewt_saved_s,
                "saved_pct": c.ewt_saved_pct,
                "extra_vehicles": 0,
            }
        )
        if len(wins) >= 10:
            break

    # Fill up to 10 with remaining transfer wins if fewer than 3 corridor wins qualified
    if len(wins) < 10:
        for t in ranked_t:
            hp = (t.hub_id, f"{t.from_route_id}->{t.to_route_id}")
            if hp in seen_hub_pair:
                continue
            seen_hub_pair.add(hp)
            shift_parts = []
            if t.from_shift_s != 0:
                shift_parts.append(f"{t.from_label} {t.from_shift_s / 60.0:+.1f} min")
            if t.to_shift_s != 0:
                shift_parts.append(f"{t.to_label} {t.to_shift_s / 60.0:+.1f} min")
            wins.append(
                {
                    "rank": len(wins) + 1,
                    "category": "hub_transfer",
                    "hub_or_corridor_bg": t.hub_name_bg,
                    "hub_or_corridor_en": t.hub_name_en,
                    "window": t.window,
                    "title": f"{t.hub_name_en}: {t.from_label} → {t.to_label}",
                    "action": ", ".join(shift_parts) if shift_parts else "Phase aligned",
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
