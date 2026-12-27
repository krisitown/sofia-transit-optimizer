"""Vectorized transfer wait, near-miss, corridor EWT, and correlated delay math."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sofia_optimizer.models import RootCauseTag, RouteDelayPrior

NEAR_MISS_WINDOW_SEC = 180.0   # Missed preceding departure by < 3 minutes
TAIL_MISS_THRESHOLD_SEC = 600.0  # >= 10 minute wait penalty threshold


@dataclass(slots=True)
class TransferEvalStats:
    """Exact wait & reliability distribution for one transfer pair."""

    scheduled_mean_wait_s: float
    stochastic_mean_wait_s: float
    stochastic_p50_wait_s: float
    stochastic_p90_wait_s: float
    tail_miss_10m_rate: float
    near_miss_rate: float
    excess_tail_10m_s: float


@dataclass(slots=True)
class CorridorEvalStats:
    """Exact combined headway, EWT, and clumping statistics for one corridor."""

    mean_headway_s: float
    ideal_wait_s: float
    actual_wait_s: float
    ewt_s: float
    clumping_index: float
    bunching_events: int
    max_gap_s: float
    bunch_threshold_s: float


def compute_scheduled_transfer_metrics(
    incoming_s: np.ndarray,
    outgoing_s: np.ndarray,
    walk_s: float,
    near_miss_s: float = NEAR_MISS_WINDOW_SEC,
) -> tuple[float, float, float]:
    """Return (mean_wait_s, tail_10m_rate, near_miss_rate) under deterministic schedule."""
    if incoming_s.size == 0 or outgoing_s.size == 0:
        return 0.0, 0.0, 0.0

    inc = np.sort(incoming_s.astype(np.float64))
    out = np.sort(outgoing_s.astype(np.float64))
    ready = inc + float(walk_s)

    idx = np.searchsorted(out, ready, side="left")
    valid = idx < out.size
    if not np.any(valid):
        return 0.0, 0.0, 0.0

    idx_v = idx[valid]
    ready_v = ready[valid]
    waits = out[idx_v] - ready_v

    # Near-miss: preceding departure left strictly < near_miss_s before passenger arrived,
    # and passenger did not catch an immediate departure (wait > 0).
    has_prev = idx_v > 0
    near_misses = np.zeros_like(waits, dtype=bool)
    if np.any(has_prev):
        prev_gap = ready_v[has_prev] - out[idx_v[has_prev] - 1]
        near_misses[has_prev] = (prev_gap > 0.0) & (prev_gap < near_miss_s) & (waits[has_prev] > 0.0)

    return (
        float(np.mean(waits)),
        float(np.mean(waits >= TAIL_MISS_THRESHOLD_SEC)),
        float(np.mean(near_misses)),
    )


def compute_stochastic_transfer_metrics(
    incoming_s: np.ndarray,
    outgoing_s: np.ndarray,
    walk_s: float,
    in_delays: np.ndarray,
    out_delays: np.ndarray,
    shift_in_s: float = 0.0,
    shift_out_s: float = 0.0,
    near_miss_s: float = NEAR_MISS_WINDOW_SEC,
    fallback_headway_s: float = 900.0,
) -> TransferEvalStats:
    """Vectorized Monte Carlo transfer wait & tail-risk evaluation across N scenarios.

    Args:
        incoming_s: shape (n_in,) scheduled arrival seconds at from_stop_id.
        outgoing_s: shape (n_out,) scheduled departure seconds at to_stop_id (extended past window end).
        walk_s: effective walking + egress time in seconds.
        in_delays: shape (n_in, N) correlated scenario delays for incoming trips.
        out_delays: shape (n_out, N) correlated scenario delays for outgoing trips.
        shift_in_s: candidate phase shift applied to incoming route (seconds).
        shift_out_s: candidate phase shift applied to outgoing route (seconds).
    """
    sched_wait, _, _ = compute_scheduled_transfer_metrics(
        incoming_s + shift_in_s,
        outgoing_s + shift_out_s,
        walk_s,
        near_miss_s=near_miss_s,
    )
    if incoming_s.size == 0 or outgoing_s.size == 0 or in_delays.shape[1] == 0:
        return TransferEvalStats(sched_wait, sched_wait, sched_wait, sched_wait, 0.0, 0.0, 0.0)

    # ready: (n_in, N), deps: (n_out, N)
    ready = (incoming_s.astype(np.float32) + np.float32(shift_in_s + walk_s))[:, None] + in_delays
    deps = (outgoing_s.astype(np.float32) + np.float32(shift_out_s))[:, None] + out_delays

    # Broadcast diff: (n_out, n_in, N) = deps - ready
    # Positive/zero entries are feasible catches; negative entries are missed earlier departures.
    diff = deps[:, None, :] - ready[None, :, :]

    # Minimum non-negative wait across outgoing departures
    big = np.float32(1e9)
    pos_diff = np.where(diff >= 0.0, diff, big)
    waits = np.min(pos_diff, axis=0)  # shape (n_in, N)

    # Guard against rare edge case where a huge late shift exceeds the last buffered departure
    unmatched = waits >= np.float32(1e8)
    if np.any(unmatched):
        waits = np.where(unmatched, np.float32(fallback_headway_s), waits)

    # Near-miss: at least one outgoing vehicle departed in (-near_miss_s, 0) before passenger arrived
    # AND passenger actually had to wait (> 0s) for the next vehicle.
    missed_recent = np.any((diff < 0.0) & (diff > np.float32(-near_miss_s)), axis=0) & (waits > 0.0)

    flat_w = waits.ravel()
    mean_w = float(np.mean(flat_w))
    p50_w, p90_w = np.percentile(flat_w, [50.0, 90.0])
    tail_rate = float(np.mean(flat_w >= TAIL_MISS_THRESHOLD_SEC))
    excess_tail = float(np.mean(np.maximum(0.0, flat_w - TAIL_MISS_THRESHOLD_SEC)))
    nm_rate = float(np.mean(missed_recent))

    return TransferEvalStats(
        scheduled_mean_wait_s=float(sched_wait),
        stochastic_mean_wait_s=mean_w,
        stochastic_p50_wait_s=float(p50_w),
        stochastic_p90_wait_s=float(p90_w),
        tail_miss_10m_rate=tail_rate,
        near_miss_rate=nm_rate,
        excess_tail_10m_s=excess_tail,
    )


def compute_fast_stochastic_transfer_cost(
    incoming_s: np.ndarray,
    outgoing_s: np.ndarray,
    walk_s: float,
    in_delays: np.ndarray,
    out_delays: np.ndarray,
    shift_in_s: float,
    shift_out_s: float,
    tail_excess_weight: float = 1.6,
    tail_prob_penalty_s: float = 240.0,
    near_miss_penalty_s: float = 90.0,
    fallback_headway_s: float = 900.0,
) -> float:
    """Fast scalar stochastic cost per transfer pair for inner-loop Monte Carlo search.

    Avoids percentile sorting (O(M log M)) and computes exact expected wait +
    >=10 min tail penalty + near-miss penalty in one vectorized pass.
    """
    ready = (incoming_s + np.float32(shift_in_s + walk_s))[:, None] + in_delays
    deps = (outgoing_s + np.float32(shift_out_s))[:, None] + out_delays
    diff = deps[:, None, :] - ready[None, :, :]

    big = np.float32(1e9)
    waits = np.min(np.where(diff >= 0.0, diff, big), axis=0)
    unmatched = waits >= np.float32(1e8)
    if np.any(unmatched):
        waits = np.where(unmatched, np.float32(fallback_headway_s), waits)

    missed_recent = np.any((diff < 0.0) & (diff > np.float32(-NEAR_MISS_WINDOW_SEC)), axis=0) & (waits > 0.0)

    mean_w = float(np.mean(waits))
    excess_tail = float(np.mean(np.maximum(np.float32(0.0), waits - np.float32(TAIL_MISS_THRESHOLD_SEC))))
    tail_prob = float(np.mean(waits >= np.float32(TAIL_MISS_THRESHOLD_SEC)))
    nm_prob = float(np.mean(missed_recent))

    return (
        mean_w
        + tail_excess_weight * excess_tail
        + tail_prob_penalty_s * tail_prob
        + near_miss_penalty_s * nm_prob
    )


def compute_corridor_ewt_1d(departure_times_s: np.ndarray) -> CorridorEvalStats:
    """Compute exact Excess Waiting Time (EWT) and Clumping Index for a 1D departure array."""
    if departure_times_s.size < 2:
        return CorridorEvalStats(0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 120.0)

    times = np.sort(departure_times_s.astype(np.float64))
    headways = np.diff(times)
    total_span = float(np.sum(headways))
    if total_span <= 0.0:
        return CorridorEvalStats(0.0, 0.0, 0.0, 0.0, 1.0, int(headways.size), 0.0, 120.0)

    mean_h = float(np.mean(headways))
    ideal_wait = 0.5 * mean_h
    actual_wait = 0.5 * float(np.sum(headways ** 2)) / total_span
    ewt = max(0.0, actual_wait - ideal_wait)
    bunch_thresh = min(120.0, 0.5 * mean_h)
    bunch_mask = headways <= bunch_thresh
    clumping = float(np.mean(bunch_mask))
    return CorridorEvalStats(
        mean_headway_s=mean_h,
        ideal_wait_s=ideal_wait,
        actual_wait_s=actual_wait,
        ewt_s=ewt,
        clumping_index=clumping,
        bunching_events=int(np.sum(bunch_mask)),
        max_gap_s=float(np.max(headways)),
        bunch_threshold_s=bunch_thresh,
    )


def compute_stochastic_corridor_ewt(
    per_route_times_s: list[np.ndarray],
    per_route_delays: list[np.ndarray],
    per_route_shifts_s: list[float],
    window_start_s: float,
    window_end_s: float,
) -> tuple[float, float, float]:
    """Vectorized Monte Carlo corridor EWT, clumping index, and mean max gap across N scenarios.

    Args:
        per_route_times_s: list of (n_k,) arrays of scheduled departures for each route in corridor.
        per_route_delays: list of (n_k, N) arrays of correlated scenario delays.
        per_route_shifts_s: list of candidate phase shifts (seconds) per route.
        window_start_s, window_end_s: rush window bounds to keep headway evaluation focused on window.

    Returns:
        (mean_ewt_s, mean_clumping_index, mean_max_gap_s)
    """
    if not per_route_times_s:
        return 0.0, 0.0, 0.0

    shifted_blocks: list[np.ndarray] = []
    for times, delays, shift in zip(per_route_times_s, per_route_delays, per_route_shifts_s):
        if times.size == 0:
            continue
        shifted_blocks.append((times.astype(np.float32) + np.float32(shift))[:, None] + delays)

    if not shifted_blocks:
        return 0.0, 0.0, 0.0

    # Combine all routes in the corridor -> shape (M_total, N) and sort along axis=0
    combined = np.concatenate(shifted_blocks, axis=0)
    if combined.shape[0] < 2:
        return 0.0, 0.0, 0.0

    combined.sort(axis=0)
    # Trim boundary cushion trips outside [window_start - 180, window_end + 180] via headway mask
    # Using exact consecutive diffs for interior intervals whose midpoint falls inside the window
    headways = np.diff(combined, axis=0)  # (M_total - 1, N)
    mids = 0.5 * (combined[:-1, :] + combined[1:, :])
    in_win = (mids >= np.float32(window_start_s)) & (mids <= np.float32(window_end_s))

    # Fallback if somehow very few interior headways
    win_counts = np.sum(in_win, axis=0)
    if np.any(win_counts < 2):
        in_win = np.ones_like(headways, dtype=bool)
        win_counts = np.full(headways.shape[1], headways.shape[0], dtype=np.int64)

    hw_masked = np.where(in_win, headways, np.float32(0.0))
    sum_h = np.sum(hw_masked, axis=0)
    sum_h2 = np.sum(hw_masked * hw_masked, axis=0)
    valid = sum_h > 0.0
    if not np.any(valid):
        return 0.0, 0.0, 0.0

    mean_h = sum_h[valid] / win_counts[valid]
    ideal_w = 0.5 * mean_h
    actual_w = 0.5 * sum_h2[valid] / sum_h[valid]
    ewt = np.maximum(0.0, actual_w - ideal_w)

    bunch_thresh = np.minimum(np.float32(120.0), np.float32(0.5) * mean_h)
    clump_hits = np.sum(in_win[:, valid] & (headways[:, valid] <= bunch_thresh[None, :]), axis=0)
    clumping = clump_hits / win_counts[valid]
    max_gap = np.max(hw_masked[:, valid], axis=0)

    return float(np.mean(ewt)), float(np.mean(clumping)), float(np.mean(max_gap))


def classify_transfer_root_cause(
    from_headway_s: float,
    to_headway_s: float,
    sched_wait_s: float,
    stoch_wait_s: float,
    near_miss_rate: float,
    sched_near_miss_rate: float,
) -> RootCauseTag:
    """Classify the primary operational root cause of transfer waiting/misses.

    Tags:
      - `headway_beat`: non-harmonic incoming/outgoing headways produce cyclic beat drift.
      - `incoming_delay_drift`: schedule looks tight/viable, but rush delay causes misses.
      - `schedule_misalignment`: deterministic offset places arrivals behind departures.
      - `well_aligned`: low wait and low near-miss risk.
    """
    h1 = max(from_headway_s, 60.0)
    h2 = max(to_headway_s, 60.0)
    ratio = max(h1, h2) / min(h1, h2)
    nearest_int = round(ratio)
    non_harmonic = (
        h1 >= 240.0
        and h2 >= 240.0
        and abs(ratio - nearest_int) > 0.14
    )

    delay_jump = stoch_wait_s - sched_wait_s
    if delay_jump >= 60.0 or (
        delay_jump >= 45.0 and near_miss_rate >= 0.25 and sched_near_miss_rate < 0.15 and sched_wait_s <= 0.45 * h2
    ):
        return "incoming_delay_drift"

    if sched_wait_s >= 0.52 * h2 or sched_near_miss_rate >= 0.25:
        if non_harmonic and sched_wait_s < 0.62 * h2 and sched_near_miss_rate < 0.35:
            return "headway_beat"
        return "schedule_misalignment"

    if non_harmonic and (stoch_wait_s >= 0.48 * h2 or near_miss_rate >= 0.20):
        return "headway_beat"

    if stoch_wait_s <= 0.42 * h2 and near_miss_rate < 0.18:
        return "well_aligned"

    return "schedule_misalignment"


def generate_correlated_route_delays(
    route_ids: list[str],
    route_priors: dict[str, RouteDelayPrior],
    trip_counts: dict[str, int],
    route_zone_map: dict[str, int],
    n_scenarios: int,
    seed: int = 42,
    rho_city: float = 0.35,
    rho_zone: float = 0.30,
) -> dict[str, np.ndarray]:
    """Generate correlated rush-hour delay tensors per route for Monte Carlo evaluation.

    Returns dict mapping `route_id -> float32 ndarray of shape (trip_count, n_scenarios)`.
    Surface routes share a city-wide rush congestion factor `z_city` and a corridor/hub zone
    factor `z_zone`, plus positive-skewed trip-level variability. Metro routes experience only
    tiny independent rail jitter (~15s std, zero drift).
    """
    rng = np.random.default_rng(seed)
    z_city = rng.standard_normal(n_scenarios).astype(np.float32)
    n_zones = max(route_zone_map.values(), default=0) + 1
    z_zones = rng.standard_normal((n_zones, n_scenarios)).astype(np.float32)

    idiosync_w = float(np.sqrt(max(0.05, 1.0 - rho_city**2 - rho_zone**2)))

    result: dict[str, np.ndarray] = {}
    for rid in route_ids:
        n_trips = trip_counts.get(rid, 0)
        if n_trips <= 0:
            result[rid] = np.zeros((0, n_scenarios), dtype=np.float32)
            continue

        prior = route_priors.get(rid)
        if prior is None or (prior.mean_delay_s == 0.0 and prior.std_delay_s == 0.0):
            result[rid] = np.zeros((n_trips, n_scenarios), dtype=np.float32)
            continue

        mu, sigma, rtype = prior.mean_delay_s, prior.std_delay_s, prior.route_type

        if rtype == 1:
            # Metro: high-reliability dedicated rail anchor (only when empirical sigma > 0)
            raw = rng.normal(0.0, sigma, size=(n_trips, n_scenarios)).astype(np.float32)
            result[rid] = np.clip(raw, -45.0, 60.0)
            continue

        zone_idx = route_zone_map.get(rid, 0)
        z_eps = rng.standard_normal((n_trips, n_scenarios)).astype(np.float32)
        z_comb = (
            np.float32(rho_city) * z_city[None, :]
            + np.float32(rho_zone) * z_zones[zone_idx][None, :]
            + np.float32(idiosync_w) * z_eps
        )
        # Mild right skew (lognormal-like traffic tail): y = exp(0.28 * z) standardized to mean 0, std 1
        # E[exp(a Z)] = exp(a^2 / 2), Var = (exp(a^2) - 1) * exp(a^2)
        a = np.float32(0.28)
        raw_skew = np.exp(a * np.clip(z_comb, -3.5, 3.5))
        e_skew = np.float32(np.exp(0.5 * 0.28 * 0.28))
        sd_skew = np.float32(np.sqrt((np.exp(0.28 * 0.28) - 1.0) * np.exp(0.28 * 0.28)))
        z_skew = (raw_skew - e_skew) / sd_skew

        delays = np.float32(mu) + np.float32(sigma) * z_skew
        # Surface vehicles rarely leave more than 60s early; cap extreme 4-sigma spikes cleanly
        upper_cap = np.float32(mu + 3.5 * sigma)
        result[rid] = np.clip(delays, np.float32(-60.0), upper_cap)

    return result
