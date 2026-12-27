"""Pydantic data models for Sofia Zero-Budget Timetable Optimizer."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


ModeName = Literal["Tram", "Metro", "Bus", "Trolleybus", "Other"]
CalibrationMode = Literal["empirical_rt", "schedule_only"]
RootCauseTag = Literal["schedule_misalignment", "incoming_delay_drift", "headway_beat", "well_aligned"]
RegimeName = Literal["AM_RUSH", "PM_RUSH", "OFF_PEAK"]


class RushWindow(BaseModel):
    """Named rush-hour analysis window in seconds since service-day midnight."""

    name: str
    start_sec: int
    end_sec: int

    @property
    def duration_sec(self) -> int:
        return self.end_sec - self.start_sec

    @property
    def label(self) -> str:
        sh, sm = divmod(self.start_sec // 60, 60)
        eh, em = divmod(self.end_sec // 60, 60)
        return f"{sh:02d}:{sm:02d}–{eh:02d}:{em:02d}"


DEFAULT_RUSH_WINDOWS: tuple[RushWindow, ...] = (
    RushWindow(name="AM_RUSH", start_sec=7 * 3600 + 30 * 60, end_sec=9 * 3600 + 30 * 60),
    RushWindow(name="PM_RUSH", start_sec=17 * 3600, end_sec=19 * 3600 + 30 * 60),
)


class TelemetryBucket(BaseModel):
    """Distribution count and share for an enum telemetry field."""

    code: int | None
    label: str
    count: int
    share_pct: float


class RouteTelemetryStats(BaseModel):
    """Observed real-time crowding, congestion, and delay summary for one route."""

    route_id: str
    route_short_name: str
    mode: ModeName
    vp_observations: int = 0
    tu_observations: int = 0
    mean_speed_kmh: float | None = None
    crowding_score: float = 0.0
    crowding_multiplier: float = 1.0
    congestion_score: float = 0.0
    observed_mean_delay_s: float | None = None
    observed_p90_delay_s: float | None = None


class RtTelemetrySummary(BaseModel):
    """Summary of captured GTFS-RT vehicle_positions, trip_updates, and alerts."""

    has_realtime_data: bool
    calibration_mode: CalibrationMode
    calibration_reason: str
    rt_service_dates: list[str] = Field(default_factory=list)
    vp_rows: int = 0
    vp_distinct_vehicles: int = 0
    vp_distinct_trips: int = 0
    vp_distinct_routes: int = 0
    vp_time_span_minutes: float = 0.0
    tu_rows: int = 0
    tu_distinct_trips: int = 0
    tu_static_join_rate_pct: float = 0.0
    tu_valid_delay_rows: int = 0
    tu_delay_p10_s: float | None = None
    tu_delay_p50_s: float | None = None
    tu_delay_p90_s: float | None = None
    tu_delay_mean_s: float | None = None
    alerts_rows: int = 0
    occupancy_populated_pct: float = 0.0
    congestion_populated_pct: float = 0.0
    occupancy_distribution: list[TelemetryBucket] = Field(default_factory=list)
    congestion_distribution: list[TelemetryBucket] = Field(default_factory=list)
    current_status_distribution: list[TelemetryBucket] = Field(default_factory=list)
    speed_kmh_quantiles: dict[str, float] = Field(default_factory=dict)
    hybrid_arrival_events_total: int = 0
    hybrid_arrival_events_gps: int = 0
    hybrid_arrival_events_tu_fallback: int = 0
    route_stats: dict[str, RouteTelemetryStats] = Field(default_factory=dict)


class RouteDelayPrior(BaseModel):
    """Rush-hour stochastic delay parameters for one route."""

    route_id: str
    route_short_name: str
    route_type: int
    mode: ModeName
    mean_delay_s: float
    std_delay_s: float
    drift_s_per_stop: float
    congestion_score: float
    crowding_multiplier: float
    sample_size: int
    mode_tag: CalibrationMode


class SegmentRuntimeAudit(BaseModel):
    """Scheduled vs. empirical/calibrated inter-stop segment runtime audit."""

    route_id: str
    route_short_name: str
    mode: ModeName
    direction_id: int
    from_stop_id: str
    to_stop_id: str
    from_stop_name_bg: str
    from_stop_name_en: str
    to_stop_name_bg: str
    to_stop_name_en: str
    hour_bin: int
    scheduled_sec: float
    empirical_sec: float
    delta_sec: float
    p90_delta_sec: float
    n_observations: int
    systematic_drift: bool
    mode_tag: CalibrationMode


class ETLResult(BaseModel):
    """Output of Module 1 (DuckDB Empirical ETL)."""

    gtfs_zip_path: str
    static_snapshot_date: str | None
    target_service_date: str
    calibration_mode: CalibrationMode
    rt_telemetry: RtTelemetrySummary
    route_delay_priors: dict[str, RouteDelayPrior]
    segment_audits: list[SegmentRuntimeAudit]
    flagged_drift_routes: list[dict[str, Any]] = Field(default_factory=list)


class HubSummary(BaseModel):
    """Aggregated Sofia transit interchange hub."""

    hub_id: str
    name_bg: str
    name_en: str
    lat: float
    lon: float
    is_metro_hub: bool
    metro_lines: list[str] = Field(default_factory=list)
    surface_routes: list[str] = Field(default_factory=list)
    transfer_pair_count: int = 0
    weighted_mean_wait_s: float = 0.0
    weighted_p90_wait_s: float = 0.0
    near_miss_rate: float = 0.0


class TransferAuditEntry(BaseModel):
    """Detailed audit metrics for one directional inter-line hub transfer pair."""

    pair_id: str
    hub_id: str
    hub_name_bg: str
    hub_name_en: str
    hub_lat: float
    hub_lon: float
    is_metro_hub: bool
    window: str
    from_route_id: str
    from_route_short_name: str
    from_mode: ModeName
    from_route_type: int
    from_direction_id: int
    from_headsign: str
    from_stop_id: str
    from_stop_name_bg: str
    from_stop_name_en: str
    to_route_id: str
    to_route_short_name: str
    to_mode: ModeName
    to_route_type: int
    to_direction_id: int
    to_headsign: str
    to_stop_id: str
    to_stop_name_bg: str
    to_stop_name_en: str
    gtfs_min_transfer_time_s: int
    effective_walk_time_s: int
    from_headway_s: float
    to_headway_s: float
    from_trips_in_window: int
    to_trips_in_window: int
    importance_weight: float
    crowding_multiplier: float
    scheduled_mean_wait_s: float
    stochastic_mean_wait_s: float
    stochastic_p50_wait_s: float
    stochastic_p90_wait_s: float
    tail_miss_10m_rate: float
    near_miss_rate: float
    root_cause: RootCauseTag
    is_optimizable: bool
    incoming_times_s: list[int] = Field(default_factory=list)
    outgoing_times_s: list[int] = Field(default_factory=list)


class CorridorAuditEntry(BaseModel):
    """Detailed joint-corridor clumping and EWT metrics."""

    corridor_id: str
    corridor_name_bg: str
    corridor_name_en: str
    window: str
    anchor_stop_code: str
    anchor_stop_id: str
    anchor_stop_name_bg: str
    anchor_stop_name_en: str
    anchor_lat: float
    anchor_lon: float
    shared_stop_codes: list[str]
    shared_stop_names_bg: list[str]
    shared_stop_names_en: list[str]
    shared_stop_count: int
    route_ids: list[str]
    route_short_names: list[str]
    route_labels: list[str]
    modes: list[ModeName]
    total_departures: int
    mean_combined_headway_s: float
    ideal_wait_s: float
    scheduled_actual_wait_s: float
    scheduled_ewt_s: float
    stochastic_ewt_s: float
    clumping_index: float
    bunching_events: int
    max_gap_s: float
    importance_weight: float
    per_route_departures_s: dict[str, list[int]] = Field(default_factory=dict)


class AuditResult(BaseModel):
    """Output of Module 2 (Sofia Transfer & Joint-Corridor Auditor)."""

    service_date: str
    date_resolution_note: str
    calibration_mode: CalibrationMode
    active_trips_total: int
    active_routes_total: int
    active_surface_routes_rush: int
    windows: list[RushWindow]
    hubs: list[HubSummary]
    transfers: list[TransferAuditEntry]
    corridors: list[CorridorAuditEntry]
    summary_metrics: dict[str, Any]


class FleetNeutralProof(BaseModel):
    """Mathematical verification that 0 new buses/trams/trolleybuses are needed."""

    verified: bool
    regime_mode: str = "am_pm_independent_midday_untouched"
    shift_granularity_s: int = 60
    metro_routes_locked: list[str]
    metro_max_abs_shift_s: int
    baseline_trip_count: int
    optimized_trip_count: int
    trip_count_delta: int
    baseline_distinct_blocks: int
    optimized_distinct_blocks: int
    block_count_delta: int
    baseline_peak_concurrent_vehicles: int
    optimized_peak_concurrent_vehicles: int
    extra_vehicles_required: int
    block_turnaround_violations: int
    headway_preservation_max_error_s: float
    tram_gauge_violations: int
    routes_shifted_count: int
    routes_shifted_am_count: int = 0
    routes_shifted_pm_count: int = 0
    max_abs_route_shift_s: int
    min_transition_layover_before_s: int | None = None
    min_transition_layover_after_s: int | None = None
    notes: list[str] = Field(default_factory=list)


class RouteShiftDecision(BaseModel):
    """Optimal time-of-day regime phase shift decision for one active route."""

    route_id: str
    route_short_name: str
    mode: ModeName
    route_type: int
    route_label: str
    shift_sec: int
    shift_am_s: int = 0
    shift_midday_s: int = 0
    shift_pm_s: int = 0
    shift_steps_60s: int = 0
    shift_steps_30s: int = 0
    rush_headway_s: float
    max_allowed_shift_s: int
    am_bounds_s: list[int] = Field(default_factory=lambda: [0, 0])
    pm_bounds_s: list[int] = Field(default_factory=lambda: [0, 0])
    trips_shifted: int
    am_trips_shifted: int = 0
    pm_trips_shifted: int = 0
    midday_trips_untouched: int = 0
    blocks_count: int
    first_trip_before: str
    first_trip_after: str
    last_trip_before: str
    last_trip_after: str
    min_block_layover_before_s: int | None = None
    min_block_layover_after_s: int | None = None
    min_transition_layover_before_s: int | None = None
    min_transition_layover_after_s: int | None = None
    sample_timetable: dict[str, Any] = Field(default_factory=dict)


class TransferBeforeAfter(BaseModel):
    """Out-of-sample before/after transfer performance comparison."""

    pair_id: str
    hub_id: str
    hub_name_bg: str
    hub_name_en: str
    hub_lat: float
    hub_lon: float
    is_metro_hub: bool
    window: str
    from_route_id: str
    from_label: str
    from_mode: ModeName
    from_headsign: str
    from_stop_name_bg: str
    from_stop_name_en: str
    to_route_id: str
    to_label: str
    to_mode: ModeName
    to_headsign: str
    to_stop_name_bg: str
    to_stop_name_en: str
    from_shift_s: int
    to_shift_s: int
    from_shift_am_s: int = 0
    from_shift_pm_s: int = 0
    to_shift_am_s: int = 0
    to_shift_pm_s: int = 0
    effective_walk_time_s: int
    importance_weight: float
    root_cause_before: RootCauseTag
    baseline_sched_wait_s: float
    optimized_sched_wait_s: float
    baseline_mean_wait_s: float
    optimized_mean_wait_s: float
    wait_saved_s: float
    wait_saved_pct: float
    baseline_p50_wait_s: float
    optimized_p50_wait_s: float
    baseline_p90_wait_s: float
    optimized_p90_wait_s: float
    baseline_tail_miss_10m_rate: float
    optimized_tail_miss_10m_rate: float
    baseline_near_miss_rate: float
    optimized_near_miss_rate: float
    baseline_incoming_s: list[int] = Field(default_factory=list)
    optimized_incoming_s: list[int] = Field(default_factory=list)
    baseline_outgoing_s: list[int] = Field(default_factory=list)
    optimized_outgoing_s: list[int] = Field(default_factory=list)
    timetable_rows: list[dict[str, Any]] = Field(default_factory=list)
    midday_sample_hhmm: list[str] = Field(default_factory=list)
    transition_layover_proof: dict[str, Any] = Field(default_factory=dict)


class CorridorBeforeAfter(BaseModel):
    """Out-of-sample before/after joint-corridor EWT & clumping comparison."""

    corridor_id: str
    corridor_name_bg: str
    corridor_name_en: str
    window: str
    anchor_stop_code: str
    anchor_stop_name_bg: str
    anchor_stop_name_en: str
    anchor_lat: float
    anchor_lon: float
    shared_stop_count: int
    route_ids: list[str]
    route_labels: list[str]
    route_shifts_s: dict[str, int]
    importance_weight: float
    ideal_wait_s: float
    baseline_sched_ewt_s: float
    optimized_sched_ewt_s: float
    baseline_stoch_ewt_s: float
    optimized_stoch_ewt_s: float
    ewt_saved_s: float
    ewt_saved_pct: float
    baseline_clumping_index: float
    optimized_clumping_index: float
    baseline_max_gap_s: float
    optimized_max_gap_s: float
    baseline_departures: list[dict[str, Any]] = Field(default_factory=list)
    optimized_departures: list[dict[str, Any]] = Field(default_factory=list)


class RuntimeRecalibrationEntry(BaseModel):
    """Per-route running-time recalibration feasible within terminal layover slack."""

    route_id: str
    route_short_name: str
    mode: ModeName
    route_label: str
    scheduled_oneway_s: float
    estimated_rush_drift_s: float
    recommended_runtime_add_s: int
    min_terminal_layover_s: int | None
    median_terminal_layover_s: int | None
    absorbable_without_new_buses_s: int
    feasible_within_layover: bool
    status: Literal["fully_absorbable", "partially_absorbable", "layover_constrained"]
    top_segments: list[dict[str, Any]] = Field(default_factory=list)


class StageEvaluation(BaseModel):
    """Objective & KPI metrics for one solver stage on train and held-out scenarios."""

    stage: Literal["baseline", "cpsat_warmstart", "stochastic_optimized"]
    train_objective: float
    val_objective: float
    val_weighted_mean_wait_s: float
    val_weighted_p90_wait_s: float
    val_weighted_tail_miss_10m_rate: float
    val_weighted_near_miss_rate: float
    val_weighted_corridor_ewt_s: float
    val_weighted_corridor_clumping: float
    val_sched_corridor_ewt_s: float


class OptimizationResult(BaseModel):
    """Complete output of Module 3 (Zero-New-Bus Timetable Optimizer)."""

    service_date: str
    calibration_mode: CalibrationMode
    train_scenarios: int
    val_scenarios: int
    train_seed: int
    val_seed: int
    cpsat_status: str
    cpsat_solve_time_s: float
    stochastic_solve_time_s: float
    stages: dict[str, StageEvaluation]
    headline_gains: dict[str, Any]
    route_shifts: list[RouteShiftDecision]
    transfer_results: list[TransferBeforeAfter]
    corridor_results: list[CorridorBeforeAfter]
    top_10_quick_wins: list[dict[str, Any]]
    runtime_recalibration: list[RuntimeRecalibrationEntry]
    fleet_neutral_proof: FleetNeutralProof


class ModePunctualitySummary(BaseModel):
    """Empirical on-time / early / late distribution for the network or one transit mode."""

    mode: str  # "All" | "Bus" | "Tram" | "Trolleybus"
    observations: int
    distinct_trips: int
    distinct_routes: int
    early_pct: float           # delay < -60s
    on_time_pct: float         # -60s <= delay <= +180s
    slightly_late_pct: float   # +180s < delay <= +300s
    very_late_pct: float       # +300s < delay <= +600s
    severely_late_pct: float   # delay > +600s
    late_over_3m_pct: float    # delay > +180s
    late_over_5m_pct: float    # delay > +300s
    mean_delay_s: float
    p50_delay_s: float
    p90_delay_s: float
    mean_speed_kmh: float | None = None


class HourlyPunctualityPoint(BaseModel):
    """Empirical delay statistics for one hour of the day (05:00-23:00)."""

    hour: int
    label: str
    observations: int
    mean_delay_s: float
    p50_delay_s: float
    p90_delay_s: float
    late_over_3m_pct: float
    late_over_5m_pct: float
    bus_mean_delay_s: float | None = None
    tram_mean_delay_s: float | None = None
    trolley_mean_delay_s: float | None = None


class WeekdayPunctualityPoint(BaseModel):
    """Empirical delay statistics aggregated by day of week (Mon-Fri)."""

    weekday_idx: int  # 0=Mon .. 4=Fri
    weekday_en: str
    weekday_bg: str
    days_observed: int
    observations: int
    mean_delay_s: float
    p90_delay_s: float
    late_over_3m_pct: float


class StopDelayPoint(BaseModel):
    """Empirical mean & P90 delay at one stop along a route to show stop-by-stop buildup."""

    stop_sequence: int
    stop_id: str
    stop_name_bg: str
    stop_name_en: str
    observations: int
    mean_delay_s: float
    p90_delay_s: float


class RoutePunctualityEntry(BaseModel):
    """Empirical punctuality, speed, crowding, and stop-buildup profile for one Sofia route."""

    route_id: str
    route_short_name: str
    route_label: str
    mode: ModeName
    observations: int
    distinct_trips: int
    early_pct: float
    on_time_pct: float
    slightly_late_pct: float
    very_late_pct: float
    severely_late_pct: float
    late_over_3m_pct: float
    late_over_5m_pct: float
    mean_delay_s: float
    p50_delay_s: float
    p90_delay_s: float
    am_mean_delay_s: float | None = None
    midday_mean_delay_s: float | None = None
    pm_mean_delay_s: float | None = None
    mean_speed_kmh: float | None = None
    crowding_score: float | None = None
    standing_or_full_pct: float | None = None
    congestion_score: float | None = None
    pain_index: float | None = None
    stop_buildup: list[StopDelayPoint] = Field(default_factory=list)


class PunctualityDashboard(BaseModel):
    """100% empirical Sofia public transport punctuality & lateness dashboard payload."""

    schema_version: str = "1.0.0"
    generated_at_utc: str
    has_empirical_data: bool
    calibration_mode: CalibrationMode
    status_reason: str
    included_service_dates: list[str] = Field(default_factory=list)
    excluded_holiday_or_weekend_dates: list[str] = Field(default_factory=list)
    thresholds_sec: dict[str, int] = Field(
        default_factory=lambda: {
            "early_lt": -60,
            "on_time_max": 180,
            "slightly_late_max": 300,
            "very_late_max": 600,
        }
    )
    total_observations: int = 0
    distinct_trips: int = 0
    distinct_routes: int = 0
    capture_span_hours: float = 0.0
    overall: ModePunctualitySummary | None = None
    by_mode: list[ModePunctualitySummary] = Field(default_factory=list)
    by_hour: list[HourlyPunctualityPoint] = Field(default_factory=list)
    by_weekday: list[WeekdayPunctualityPoint] = Field(default_factory=list)
    routes: list[RoutePunctualityEntry] = Field(default_factory=list)
    top_bottleneck_segments: list[SegmentRuntimeAudit] = Field(default_factory=list)

