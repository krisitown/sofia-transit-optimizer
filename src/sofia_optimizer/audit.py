"""Module 2: Sofia Transfer Hub & Joint-Corridor Clumping Auditor.

Evaluates real inter-line transfers from Sofia's `transfers.txt` across Metro and
surface hubs (incorporating open-data radial peak-flow geometry and live crowding),
discovers shared multi-line surface corridors via normalized physical `stop_code`
sequences, and computes deterministic + stochastic wait, near-miss, Excess Waiting
Time (EWT), and clumping metrics.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

import duckdb
import numpy as np

from sofia_optimizer.gtfs_utils import (
    MODE_CAPACITY_WEIGHT,
    compute_haversine_m,
    format_route_label,
    route_type_to_mode,
)
from sofia_optimizer.metrics import (
    classify_transfer_root_cause,
    compute_corridor_ewt_1d,
    compute_scheduled_transfer_metrics,
    compute_stochastic_corridor_ewt,
    compute_stochastic_transfer_metrics,
    generate_correlated_route_delays,
)
from sofia_optimizer.models import (
    DEFAULT_RUSH_WINDOWS,
    AuditResult,
    CorridorAuditEntry,
    ETLResult,
    HubSummary,
    RushWindow,
    TransferAuditEntry,
)

METRO_MAX_WALK_SEC = 300          # Covers Orlov Most, Central Station, Mladost 1, Sofia Univ., Serdika
SURFACE_MAX_WALK_SEC = 180        # Realistic surface crosswalk/platform transfer
METRO_EGRESS_FLOOR_SEC = 75       # Minimum vertical platform-to-street egress floor
SURFACE_WALK_FLOOR_SEC = 30       # Minimum surface platform-change floor
OUTGOING_PRE_CUSHION_SEC = 1200   # 20 min before window start (handles negative shifts cleanly)
OUTGOING_POST_CUSHION_SEC = 3600  # 60 min after window end (guarantees next departure exists)
CORRIDOR_CUSHION_SEC = 1200

# Sofia historic CBD centroid (Serdika) for open-data AM inbound / PM outbound commuter flow orientation
SOFIA_CBD_LAT = 42.6977
SOFIA_CBD_LON = 23.3219
OUTER_HUB_RADIUS_M = 2300.0


def _discover_hubs(
    con: duckdb.DuckDBPyConnection,
    windows: tuple[RushWindow, ...],
    max_surface_hubs: int = 14,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Discover Sofia Metro hubs (merging twin interchange stations <=220m) and top surface hubs."""
    win_clauses = " OR ".join(
        f"(departure_sec BETWEEN {w.start_sec} AND {w.end_sec})" for w in windows
    )

    # 1) Active Metro station stops (route_type = 1)
    metro_rows = con.execute(
        f"""
        SELECT
            stop_id,
            MIN(stop_name_bg) AS name_bg,
            MIN(stop_name_en) AS name_en,
            AVG(stop_lat) AS lat,
            AVG(stop_lon) AS lon,
            string_agg(DISTINCT route_short_name, ',' ORDER BY route_short_name) AS lines,
            COUNT(*) AS rush_deps
        FROM active_stop_times
        WHERE route_type = 1 AND ({win_clauses})
        GROUP BY stop_id
        ORDER BY rush_deps DESC, stop_id
        """
    ).fetchall()

    hubs: dict[str, dict[str, Any]] = {}
    metro_stop_to_hub: dict[str, str] = {}

    for stop_id, name_bg, name_en, lat, lon, lines_csv, _deps in metro_rows:
        sid = str(stop_id)
        lat_f, lon_f = float(lat), float(lon)
        lines = [x for x in str(lines_csv).split(",") if x]

        matched_hub_id: str | None = None
        for hid, hmeta in hubs.items():
            if compute_haversine_m(lat_f, lon_f, hmeta["lat"], hmeta["lon"]) <= 220.0:
                matched_hub_id = hid
                break

        if matched_hub_id is not None:
            hmeta = hubs[matched_hub_id]
            hmeta["anchor_stop_ids"].add(sid)
            hmeta["metro_lines"] = sorted(set(hmeta["metro_lines"]) | set(lines))
            if len(str(name_bg)) < len(hmeta["name_bg"]):
                hmeta["name_bg"] = str(name_bg)
                hmeta["name_en"] = str(name_en)
            metro_stop_to_hub[sid] = matched_hub_id
        else:
            hid = f"HUB_{sid}"
            hubs[hid] = {
                "hub_id": hid,
                "name_bg": str(name_bg),
                "name_en": str(name_en),
                "lat": lat_f,
                "lon": lon_f,
                "dist_cbd_m": compute_haversine_m(lat_f, lon_f, SOFIA_CBD_LAT, SOFIA_CBD_LON),
                "is_metro_hub": True,
                "metro_lines": sorted(set(lines)),
                "anchor_stop_ids": {sid},
            }
            metro_stop_to_hub[sid] = hid

    # 2) Top surface-only multi-line hubs (physical stop codes with >=5 distinct rush surface routes,
    #    at least 300m away from existing Metro or surface hubs).
    surf_rows = con.execute(
        f"""
        SELECT
            physical_stop_code,
            MIN(stop_name_bg) AS name_bg,
            MIN(stop_name_en) AS name_en,
            AVG(stop_lat) AS lat,
            AVG(stop_lon) AS lon,
            COUNT(DISTINCT route_id) AS n_routes,
            COUNT(*) AS rush_deps
        FROM active_stop_times
        WHERE route_type != 1 AND ({win_clauses})
        GROUP BY physical_stop_code
        HAVING COUNT(DISTINCT route_id) >= 5
        ORDER BY n_routes DESC, rush_deps DESC
        """
    ).fetchall()

    surf_added = 0
    for scode, name_bg, name_en, lat, lon, _n_routes, _deps in surf_rows:
        if surf_added >= max_surface_hubs:
            break
        lat_f, lon_f = float(lat), float(lon)
        too_close = any(
            compute_haversine_m(lat_f, lon_f, h["lat"], h["lon"]) <= 380.0
            for h in hubs.values()
        )
        if too_close:
            continue
        hid = f"HUB_SURF_{scode}"
        hubs[hid] = {
            "hub_id": hid,
            "name_bg": str(name_bg),
            "name_en": str(name_en),
            "lat": lat_f,
            "lon": lon_f,
            "dist_cbd_m": compute_haversine_m(lat_f, lon_f, SOFIA_CBD_LAT, SOFIA_CBD_LON),
            "is_metro_hub": False,
            "metro_lines": [],
            "anchor_stop_ids": set(),
            "anchor_stop_code": str(scode),
        }
        surf_added += 1

    # Map all active stops to nearest hub within 360m (covers Central Station & Orlov Most plazas cleanly)
    active_stops = con.execute(
        f"""
        SELECT DISTINCT stop_id, physical_stop_code, stop_lat, stop_lon
        FROM active_stop_times
        WHERE ({win_clauses})
        """
    ).fetchall()

    stop_to_hub: dict[str, str] = dict(metro_stop_to_hub)
    hub_list = list(hubs.values())
    for stop_id, _scode, lat, lon in active_stops:
        sid = str(stop_id)
        if sid in stop_to_hub:
            continue
        lat_f, lon_f = float(lat), float(lon)
        best_hid: str | None = None
        best_dist = 360.0
        for h in hub_list:
            d = compute_haversine_m(lat_f, lon_f, h["lat"], h["lon"])
            if d < best_dist:
                best_dist = d
                best_hid = h["hub_id"]
        if best_hid is not None:
            stop_to_hub[sid] = best_hid

    return hubs, stop_to_hub


def _load_route_stop_sequences(
    con: duckdb.DuckDBPyConnection,
) -> tuple[dict[tuple[str, int], list[str]], dict[tuple[str, int], str]]:
    """Return canonical stop_code sequence and radial orientation ('inbound'/'outbound'/'crosstown') per (route_id, dir)."""
    rows = con.execute(
        """
        WITH trip_lens AS (
            SELECT
                route_id,
                direction_id,
                trip_id,
                COUNT(*) AS n_stops,
                ROW_NUMBER() OVER (
                    PARTITION BY route_id, direction_id
                    ORDER BY COUNT(*) DESC, trip_id ASC
                ) AS rn
            FROM active_stop_times
            GROUP BY route_id, direction_id, trip_id
        )
        SELECT
            st.route_id,
            st.direction_id,
            st.physical_stop_code,
            st.stop_lat,
            st.stop_lon
        FROM active_stop_times st
        JOIN trip_lens tl ON tl.trip_id = st.trip_id AND tl.rn = 1
        ORDER BY st.route_id, st.direction_id, st.stop_sequence
        """
    ).fetchall()

    seqs: dict[tuple[str, int], list[str]] = defaultdict(list)
    endpoints: dict[tuple[str, int], list[tuple[float, float]]] = defaultdict(list)
    for rid, did, scode, lat, lon in rows:
        key = (str(rid), int(did))
        seqs[key].append(str(scode))
        endpoints[key].append((float(lat), float(lon)))

    orientations: dict[tuple[str, int], str] = {}
    for key, pts in endpoints.items():
        if len(pts) < 2:
            orientations[key] = "crosstown"
            continue
        d_start = compute_haversine_m(pts[0][0], pts[0][1], SOFIA_CBD_LAT, SOFIA_CBD_LON)
        d_end = compute_haversine_m(pts[-1][0], pts[-1][1], SOFIA_CBD_LAT, SOFIA_CBD_LON)
        if d_end < d_start - 350.0:
            orientations[key] = "inbound"
        elif d_end > d_start + 350.0:
            orientations[key] = "outbound"
        else:
            orientations[key] = "crosstown"

    return dict(seqs), orientations


def _routes_share_onward_trunk(
    seq_from: list[str] | None,
    seq_to: list[str] | None,
    from_code: str,
    to_code: str,
    min_shared: int = 3,
) -> bool:
    """Return True if `to_route` duplicates >= `min_shared` onward stops of `from_route`."""
    if not seq_from or not seq_to:
        return False
    try:
        idx_f = seq_from.index(from_code)
    except ValueError:
        return False
    try:
        idx_t = seq_to.index(to_code)
    except ValueError:
        return False

    onward_from = set(seq_from[idx_f + 1 : idx_f + 7])
    onward_to = set(seq_to[idx_t + 1 : idx_t + 7])
    return len(onward_from & onward_to) >= min_shared


def _peak_flow_multiplier(
    window_name: str,
    dist_cbd_m: float,
    from_rtype: int,
    to_rtype: int,
    from_orient: str,
    to_orient: str,
) -> float:
    """Open-data radial peak commuter flow weight (AM inbound, PM outbound).

    Uses pure stop GPS geometry relative to Sofia CBD (Serdika):
      - AM_RUSH: outer hubs favor inbound feeder -> inbound Metro (and radial distributors);
        central hubs favor inbound Metro -> surface distributor & cross-town surface transfers.
      - PM_RUSH: outer hubs favor outbound Metro -> outbound feeder bus/tram/trolley;
        central hubs favor surface -> outbound Metro & cross-town surface transfers.
    """
    is_am = window_name.upper().startswith("AM")
    is_outer = dist_cbd_m >= OUTER_HUB_RADIUS_M

    if from_rtype == 1 and to_rtype != 1:
        # Metro -> Surface
        if is_am:
            if not is_outer:
                return 2.0 if from_orient != "outbound" else 0.75
            # Outer AM: Metro -> local distributor (e.g. Business Park / Mladost / G.M. Dimitrov)
            return 1.35 if to_orient != "inbound" else 0.65
        else:
            # PM Rush: THE iconic Sofia commuter flow — exiting outbound Metro onto feeder bus/tram!
            if is_outer:
                if from_orient == "outbound" and to_orient != "inbound":
                    return 2.4
                return 1.2 if to_orient != "inbound" else 0.60
            return 1.4 if from_orient != "inbound" else 0.75

    if from_rtype != 1 and to_rtype == 1:
        # Surface -> Metro
        if is_am:
            if is_outer:
                if from_orient != "outbound" and to_orient == "inbound":
                    return 2.4
                return 1.25 if to_orient != "outbound" else 0.60
            return 1.3 if to_orient != "outbound" else 0.75
        else:
            if not is_outer:
                return 1.9 if to_orient != "inbound" else 0.75
            return 1.0 if from_orient != "outbound" else 0.65

    # Surface <-> Surface cross-town interchange
    return 1.35


def audit_transfers(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    windows: tuple[RushWindow, ...] = DEFAULT_RUSH_WINDOWS,
    hubs: dict[str, dict[str, Any]] | None = None,
    stop_to_hub: dict[str, str] | None = None,
    route_seqs: dict[tuple[str, int], list[str]] | None = None,
    route_orients: dict[tuple[str, int], str] | None = None,
    audit_scenarios: int = 250,
    seed: int = 101,
    max_transfers: int = 260,
    min_trips_per_window: int = 3,
) -> tuple[list[TransferAuditEntry], list[HubSummary]]:
    """Audit real hub inter-line transfers across AM & PM rush windows."""
    if hubs is None or stop_to_hub is None:
        hubs, stop_to_hub = _discover_hubs(con, windows)
    if route_seqs is None or route_orients is None:
        route_seqs, route_orients = _load_route_stop_sequences(con)

    stop_info_rows = con.execute(
        """
        SELECT stop_id, physical_stop_code, stop_name_bg, stop_name_en, stop_lat, stop_lon
        FROM stops_enriched
        """
    ).fetchall()
    stop_info = {
        str(r[0]): {
            "code": str(r[1]),
            "bg": str(r[2]),
            "en": str(r[3]),
            "lat": float(r[4]),
            "lon": float(r[5]),
        }
        for r in stop_info_rows
    }

    raw_transfers = con.execute(
        f"""
        SELECT from_stop_id, to_stop_id, CAST(COALESCE(min_transfer_time, 60) AS INTEGER) AS walk_s
        FROM transfers
        WHERE COALESCE(CAST(min_transfer_time AS INTEGER), 60) <= {METRO_MAX_WALK_SEC}
        """
    ).fetchall()

    transfer_edges: dict[tuple[str, str], int] = {}
    for fs, ts, ws in raw_transfers:
        fs_s, ts_s = str(fs), str(ts)
        if fs_s in stop_to_hub and ts_s in stop_to_hub:
            key = (fs_s, ts_s)
            if key not in transfer_edges or int(ws) < transfer_edges[key]:
                transfer_edges[key] = int(ws)

    # Add direct same-stop and same-physical-stop-code links inside hubs
    stops_by_code: dict[str, list[str]] = defaultdict(list)
    for sid in stop_to_hub:
        info = stop_info.get(sid)
        if info:
            stops_by_code[info["code"]].append(sid)

    for sid in stop_to_hub:
        transfer_edges.setdefault((sid, sid), SURFACE_WALK_FLOOR_SEC)
    for sids in stops_by_code.values():
        if len(sids) > 1:
            for s1 in sids:
                for s2 in sids:
                    if s1 != s2:
                        transfer_edges.setdefault((s1, s2), SURFACE_WALK_FLOOR_SEC)

    hub_stop_ids = list(stop_to_hub.keys())
    if not hub_stop_ids:
        return [], []

    con.execute("CREATE OR REPLACE TEMP TABLE hub_stop_filter (stop_id VARCHAR)")
    con.executemany("INSERT INTO hub_stop_filter VALUES (?)", [(s,) for s in hub_stop_ids])

    min_t = min(w.start_sec for w in windows) - OUTGOING_PRE_CUSHION_SEC
    max_t = max(w.end_sec for w in windows) + OUTGOING_POST_CUSHION_SEC

    st_rows = con.execute(
        """
        SELECT
            st.stop_id,
            st.route_id,
            st.route_short_name,
            st.route_type,
            st.direction_id,
            st.trip_headsign,
            st.arrival_sec,
            st.departure_sec
        FROM active_stop_times st
        JOIN hub_stop_filter f ON f.stop_id = st.stop_id
        WHERE st.departure_sec BETWEEN ? AND ?
        ORDER BY st.stop_id, st.route_id, st.direction_id, st.departure_sec
        """,
        [min_t, max_t],
    ).fetchall()

    sched_index: dict[tuple[str, str, int], dict[str, Any]] = {}
    stop_services: dict[str, list[tuple[str, int]]] = defaultdict(list)

    for stop_id, rid, short, rtype, did, headsign, arr_s, dep_s in st_rows:
        key = (str(stop_id), str(rid), int(did))
        entry = sched_index.get(key)
        if entry is None:
            entry = {
                "route_short_name": str(short),
                "route_type": int(rtype),
                "headsign": str(headsign),
                "arrivals": [],
                "departures": [],
            }
            sched_index[key] = entry
            stop_services[str(stop_id)].append((str(rid), int(did)))
        entry["arrivals"].append(int(arr_s))
        entry["departures"].append(int(dep_s))

    # Deduplicate by (hub_id, window, from_route_id, to_route_id) picking the dominant
    # commuter flow direction and shortest valid stop-to-stop walk!
    best_by_route_pair: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for (fs, ts), gtfs_walk in transfer_edges.items():
        hub_f = stop_to_hub.get(fs)
        hub_t = stop_to_hub.get(ts)
        if hub_f is None or hub_f != hub_t:
            continue
        from_svcs = stop_services.get(fs)
        to_svcs = stop_services.get(ts)
        if not from_svcs or not to_svcs:
            continue

        h_meta = hubs[hub_f]
        f_code = stop_info[fs]["code"]
        t_code = stop_info[ts]["code"]

        for from_rid, from_dir in from_svcs:
            f_meta = sched_index[(fs, from_rid, from_dir)]
            f_rtype = f_meta["route_type"]
            f_orient = route_orients.get((from_rid, from_dir), "crosstown")
            for to_rid, to_dir in to_svcs:
                if from_rid == to_rid:
                    continue
                t_meta = sched_index[(ts, to_rid, to_dir)]
                t_rtype = t_meta["route_type"]
                t_orient = route_orients.get((to_rid, to_dir), "crosstown")

                # Skip Metro <-> Metro pairs (both fixed)
                if f_rtype == 1 and t_rtype == 1:
                    continue

                is_metro_pair = (f_rtype == 1) or (t_rtype == 1)
                max_walk = METRO_MAX_WALK_SEC if is_metro_pair else SURFACE_MAX_WALK_SEC
                if gtfs_walk > max_walk:
                    continue

                # Exclude co-corridor duplicates (Surface -> Surface sharing onward trunk)
                if not is_metro_pair and _routes_share_onward_trunk(
                    route_seqs.get((from_rid, from_dir)),
                    route_seqs.get((to_rid, to_dir)),
                    f_code,
                    t_code,
                ):
                    continue

                eff_walk = (
                    max(gtfs_walk, METRO_EGRESS_FLOOR_SEC)
                    if is_metro_pair
                    else max(gtfs_walk, SURFACE_WALK_FLOOR_SEC)
                )

                for w in windows:
                    inc_win = [t for t in f_meta["arrivals"] if w.start_sec <= t <= w.end_sec]
                    out_win = [t for t in t_meta["departures"] if w.start_sec <= t <= w.end_sec]
                    if len(inc_win) < min_trips_per_window or len(out_win) < min_trips_per_window:
                        continue

                    out_buf = [
                        t
                        for t in t_meta["departures"]
                        if (w.start_sec - OUTGOING_PRE_CUSHION_SEC) <= t <= (w.end_sec + OUTGOING_POST_CUSHION_SEC)
                    ]
                    if len(out_buf) < min_trips_per_window:
                        continue

                    from_hw = (
                        (inc_win[-1] - inc_win[0]) / max(len(inc_win) - 1, 1)
                        if len(inc_win) > 1
                        else float(w.duration_sec)
                    )
                    to_hw = (
                        (out_win[-1] - out_win[0]) / max(len(out_win) - 1, 1)
                        if len(out_win) > 1
                        else float(w.duration_sec)
                    )
                    if from_hw > 2700.0 or to_hw > 2700.0:
                        continue

                    # Open-data importance weight w_ij (frequency, mode capacity, radial peak flow,
                    # live occupancy crowding, walk decay, and receiver headway stakes)
                    f_freq_hr = len(inc_win) / (w.duration_sec / 3600.0)
                    t_freq_hr = len(out_win) / (w.duration_sec / 3600.0)
                    cap_f = MODE_CAPACITY_WEIGHT.get(f_rtype, 1.0)
                    cap_t = MODE_CAPACITY_WEIGHT.get(t_rtype, 1.0)
                    hub_mult = 1.65 if is_metro_pair else 1.15
                    flow_mult = _peak_flow_multiplier(
                        w.name, h_meta["dist_cbd_m"], f_rtype, t_rtype, f_orient, t_orient
                    )
                    prior_f = etl.route_delay_priors.get(from_rid)
                    prior_t = etl.route_delay_priors.get(to_rid)
                    crowd_mult = math.sqrt(
                        (prior_f.crowding_multiplier if prior_f else 1.0)
                        * (prior_t.crowding_multiplier if prior_t else 1.0)
                    )
                    walk_decay = math.exp(-eff_walk / 360.0)
                    # Higher receiver headway = bigger commuter stake when you miss a bus/tram
                    headway_stakes = min(1.85, max(0.45, (to_hw / 600.0) ** 0.70))

                    weight = (
                        math.sqrt(f_freq_hr * t_freq_hr)
                        * math.sqrt(cap_f * cap_t)
                        * hub_mult
                        * flow_mult
                        * crowd_mult
                        * walk_decay
                        * headway_stakes
                    )

                    # For Metro M1+M4 shared trunk stations, group M1 and M4 under canonical trunk
                    # key so two 180-deg-offset trains don't create mutually canceling duplicates
                    # for the exact same surface bus at the same hub.
                    f_group = "METRO_M1M4" if (from_rid in {"M1", "M4"} and len(h_meta["metro_lines"]) >= 2 and {"M1", "M4"}.issubset(set(h_meta["metro_lines"]))) else from_rid
                    t_group = "METRO_M1M4" if (to_rid in {"M1", "M4"} and len(h_meta["metro_lines"]) >= 2 and {"M1", "M4"}.issubset(set(h_meta["metro_lines"]))) else to_rid
                    rp_key = (hub_f, w.name, f_group, t_group)

                    prev = best_by_route_pair.get(rp_key)
                    if prev is not None and (prev["weight"], -prev["gtfs_walk"]) >= (weight, -gtfs_walk):
                        continue

                    best_by_route_pair[rp_key] = {
                        "hub_id": hub_f,
                        "window": w.name,
                        "is_metro_pair": is_metro_pair,
                        "from_route_id": from_rid,
                        "from_short": f_meta["route_short_name"],
                        "from_rtype": f_rtype,
                        "from_dir": from_dir,
                        "from_headsign": f_meta["headsign"],
                        "from_stop_id": fs,
                        "to_route_id": to_rid,
                        "to_short": t_meta["route_short_name"],
                        "to_rtype": t_rtype,
                        "to_dir": to_dir,
                        "to_headsign": t_meta["headsign"],
                        "to_stop_id": ts,
                        "gtfs_walk": gtfs_walk,
                        "eff_walk": eff_walk,
                        "from_hw": from_hw,
                        "to_hw": to_hw,
                        "from_trips": len(inc_win),
                        "to_trips": len(out_win),
                        "weight": weight,
                        "crowd_mult": crowd_mult,
                        "inc_win": inc_win,
                        "out_buf": out_buf,
                    }

    # Balanced portfolio selection across Metro<->Surface AND Surface<->Surface hubs
    # so every major Sofia interchange (NDK, Orlov Most, Central Station, Mladost 1,
    # Vitosha, Krasno Selo, G.M. Dimitrov, Slivnitsa, Serdika, Lion's Bridge, etc.) is represented!
    metro_cands = sorted(
        (c for c in best_by_route_pair.values() if c["is_metro_pair"]),
        key=lambda c: c["weight"],
        reverse=True,
    )
    surf_cands = sorted(
        (c for c in best_by_route_pair.values() if not c["is_metro_pair"]),
        key=lambda c: c["weight"],
        reverse=True,
    )

    metro_quota = int(round(max_transfers * 0.58))
    surf_quota = max_transfers - metro_quota

    def _select_balanced(cands: list[dict[str, Any]], quota: int, per_hub_win_cap: int) -> list[dict[str, Any]]:
        chosen: list[dict[str, Any]] = []
        hw_counts: dict[tuple[str, str], int] = defaultdict(int)
        # Round-robin pass 1 (top 2 per hub/window) guarantees broad city-wide hub coverage
        for pass_cap in (2, per_hub_win_cap):
            for cand in cands:
                if len(chosen) >= quota:
                    return chosen
                if cand in chosen:
                    continue
                hwk = (cand["hub_id"], cand["window"])
                if hw_counts[hwk] >= pass_cap:
                    continue
                chosen.append(cand)
                hw_counts[hwk] += 1
        return chosen

    selected_metro = _select_balanced(metro_cands, metro_quota, per_hub_win_cap=6)
    selected_surf = _select_balanced(surf_cands, surf_quota, per_hub_win_cap=6)
    selected_cands = selected_metro + selected_surf

    # If one bucket was small (e.g., tiny synthetic GTFS fixture), fill remaining slots from the other
    if len(selected_cands) < max_transfers:
        chosen_ids = {id(c) for c in selected_cands}
        for cand in metro_cands + surf_cands:
            if len(selected_cands) >= max_transfers:
                break
            if id(cand) not in chosen_ids:
                selected_cands.append(cand)
                chosen_ids.add(id(cand))

    if not selected_cands:
        return [], []

    involved_routes = sorted(
        {c["from_route_id"] for c in selected_cands} | {c["to_route_id"] for c in selected_cands}
    )
    max_trips_per_route: dict[str, int] = defaultdict(int)
    route_zone_map: dict[str, int] = {}
    hub_id_to_zone = {hid: idx for idx, hid in enumerate(sorted(hubs.keys()))}
    for c in selected_cands:
        max_trips_per_route[c["from_route_id"]] = max(max_trips_per_route[c["from_route_id"]], len(c["inc_win"]))
        max_trips_per_route[c["to_route_id"]] = max(max_trips_per_route[c["to_route_id"]], len(c["out_buf"]))
        route_zone_map.setdefault(c["from_route_id"], hub_id_to_zone.get(c["hub_id"], 0))
        route_zone_map.setdefault(c["to_route_id"], hub_id_to_zone.get(c["hub_id"], 0))

    eff_scenarios = 1 if etl.calibration_mode == "schedule_only" else audit_scenarios
    delay_tensors = generate_correlated_route_delays(
        route_ids=involved_routes,
        route_priors=etl.route_delay_priors,
        trip_counts=max_trips_per_route,
        route_zone_map=route_zone_map,
        n_scenarios=eff_scenarios,
        seed=seed,
    )

    entries: list[TransferAuditEntry] = []
    for c in selected_cands:
        h = hubs[c["hub_id"]]
        inc_arr = np.asarray(c["inc_win"], dtype=np.float32)
        out_arr = np.asarray(c["out_buf"], dtype=np.float32)
        in_del = delay_tensors[c["from_route_id"]][: inc_arr.size, :]
        out_del = delay_tensors[c["to_route_id"]][: out_arr.size, :]

        sched_w, _sched_tail, sched_nm = compute_scheduled_transfer_metrics(
            inc_arr, out_arr, float(c["eff_walk"])
        )
        stats = compute_stochastic_transfer_metrics(
            incoming_s=inc_arr,
            outgoing_s=out_arr,
            walk_s=float(c["eff_walk"]),
            in_delays=in_del,
            out_delays=out_del,
            fallback_headway_s=float(c["to_hw"]),
        )
        root_cause = classify_transfer_root_cause(
            from_headway_s=float(c["from_hw"]),
            to_headway_s=float(c["to_hw"]),
            sched_wait_s=sched_w,
            stoch_wait_s=stats.stochastic_mean_wait_s,
            near_miss_rate=stats.near_miss_rate,
            sched_near_miss_rate=sched_nm,
        )

        fs_info = stop_info[c["from_stop_id"]]
        ts_info = stop_info[c["to_stop_id"]]
        pair_id = (
            f"{c['hub_id']}|{c['window']}|{c['from_route_id']}:d{c['from_dir']}"
            f"->{c['to_route_id']}:d{c['to_dir']}"
        )

        entries.append(
            TransferAuditEntry(
                pair_id=pair_id,
                hub_id=c["hub_id"],
                hub_name_bg=h["name_bg"],
                hub_name_en=h["name_en"],
                hub_lat=round(h["lat"], 6),
                hub_lon=round(h["lon"], 6),
                is_metro_hub=bool(h["is_metro_hub"]),
                window=c["window"],
                from_route_id=c["from_route_id"],
                from_route_short_name=c["from_short"],
                from_mode=route_type_to_mode(c["from_rtype"]),
                from_route_type=c["from_rtype"],
                from_direction_id=c["from_dir"],
                from_headsign=c["from_headsign"],
                from_stop_id=c["from_stop_id"],
                from_stop_name_bg=fs_info["bg"],
                from_stop_name_en=fs_info["en"],
                to_route_id=c["to_route_id"],
                to_route_short_name=c["to_short"],
                to_mode=route_type_to_mode(c["to_rtype"]),
                to_route_type=c["to_rtype"],
                to_direction_id=c["to_dir"],
                to_headsign=c["to_headsign"],
                to_stop_id=c["to_stop_id"],
                to_stop_name_bg=ts_info["bg"],
                to_stop_name_en=ts_info["en"],
                gtfs_min_transfer_time_s=int(c["gtfs_walk"]),
                effective_walk_time_s=int(c["eff_walk"]),
                from_headway_s=round(float(c["from_hw"]), 1),
                to_headway_s=round(float(c["to_hw"]), 1),
                from_trips_in_window=int(c["from_trips"]),
                to_trips_in_window=int(c["to_trips"]),
                importance_weight=round(float(c["weight"]), 3),
                crowding_multiplier=round(float(c["crowd_mult"]), 3),
                scheduled_mean_wait_s=round(stats.scheduled_mean_wait_s, 1),
                stochastic_mean_wait_s=round(stats.stochastic_mean_wait_s, 1),
                stochastic_p50_wait_s=round(stats.stochastic_p50_wait_s, 1),
                stochastic_p90_wait_s=round(stats.stochastic_p90_wait_s, 1),
                tail_miss_10m_rate=round(stats.tail_miss_10m_rate, 4),
                near_miss_rate=round(stats.near_miss_rate, 4),
                root_cause=root_cause,
                is_optimizable=not (c["from_rtype"] == 1 and c["to_rtype"] == 1),
                incoming_times_s=[int(x) for x in c["inc_win"]],
                outgoing_times_s=[int(x) for x in c["out_buf"]],
            )
        )

    hub_groups: dict[str, list[TransferAuditEntry]] = defaultdict(list)
    for e in entries:
        hub_groups[e.hub_id].append(e)

    hub_summaries: list[HubSummary] = []
    for hid, group in hub_groups.items():
        h = hubs[hid]
        w_sum = sum(e.importance_weight for e in group) or 1.0
        surf_labels = sorted(
            {
                format_route_label(e.from_route_short_name, e.from_route_type)
                for e in group
                if e.from_route_type != 1
            }
            | {
                format_route_label(e.to_route_short_name, e.to_route_type)
                for e in group
                if e.to_route_type != 1
            }
        )
        hub_summaries.append(
            HubSummary(
                hub_id=hid,
                name_bg=h["name_bg"],
                name_en=h["name_en"],
                lat=round(h["lat"], 6),
                lon=round(h["lon"], 6),
                is_metro_hub=bool(h["is_metro_hub"]),
                metro_lines=list(h["metro_lines"]),
                surface_routes=surf_labels,
                transfer_pair_count=len(group),
                weighted_mean_wait_s=round(
                    sum(e.importance_weight * e.stochastic_mean_wait_s for e in group) / w_sum, 1
                ),
                weighted_p90_wait_s=round(
                    sum(e.importance_weight * e.stochastic_p90_wait_s for e in group) / w_sum, 1
                ),
                near_miss_rate=round(
                    sum(e.importance_weight * e.near_miss_rate for e in group) / w_sum, 4
                ),
            )
        )

    hub_summaries.sort(key=lambda hs: (hs.is_metro_hub, hs.transfer_pair_count), reverse=True)
    return entries, hub_summaries


def audit_corridors(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    windows: tuple[RushWindow, ...] = DEFAULT_RUSH_WINDOWS,
    route_seqs: dict[tuple[str, int], list[str]] | None = None,
    min_shared_stops: int = 4,
    min_routes: int = 2,
    max_corridors_per_window: int = 20,
    audit_scenarios: int = 250,
    seed: int = 202,
) -> list[CorridorAuditEntry]:
    """Discover shared multi-line surface corridors (>=2 lines, >=4 consecutive stops) & audit EWT/clumping."""
    if route_seqs is None:
        route_seqs, _ = _load_route_stop_sequences(con)

    win_clauses = " OR ".join(
        f"(departure_sec BETWEEN {w.start_sec} AND {w.end_sec})" for w in windows
    )
    rush_surf_rows = con.execute(
        f"""
        SELECT
            route_id,
            direction_id,
            MIN(route_short_name) AS short_name,
            MIN(route_type) AS route_type,
            COUNT(DISTINCT trip_id) AS rush_trips
        FROM active_stop_times
        WHERE route_type != 1 AND ({win_clauses})
        GROUP BY route_id, direction_id
        HAVING COUNT(DISTINCT trip_id) >= 6
        """
    ).fetchall()

    active_surf_meta: dict[tuple[str, int], tuple[str, int, int]] = {
        (str(r[0]), int(r[1])): (str(r[2]), int(r[3]), int(r[4]))
        for r in rush_surf_rows
    }

    code_rows = con.execute(
        """
        SELECT
            physical_stop_code,
            MIN(stop_id) AS rep_stop_id,
            MIN(stop_name_bg) AS name_bg,
            MIN(stop_name_en) AS name_en,
            AVG(stop_lat) AS lat,
            AVG(stop_lon) AS lon
        FROM stops_enriched
        GROUP BY physical_stop_code
        """
    ).fetchall()
    code_info = {
        str(r[0]): {
            "stop_id": str(r[1]),
            "bg": str(r[2]),
            "en": str(r[3]),
            "lat": float(r[4]),
            "lon": float(r[5]),
        }
        for r in code_rows
    }

    ngram_routes: dict[tuple[str, ...], set[tuple[str, int]]] = defaultdict(set)
    for (rid, did), seq in route_seqs.items():
        if (rid, did) not in active_surf_meta or len(seq) < min_shared_stops:
            continue
        for i in range(len(seq) - min_shared_stops + 1):
            gram = tuple(seq[i : i + min_shared_stops])
            if len(set(gram)) < min_shared_stops:
                continue
            ngram_routes[gram].add((rid, did))

    shared_grams: dict[tuple[str, ...], set[tuple[str, int]]] = {}
    for gram, rset in ngram_routes.items():
        if len({rid for rid, _ in rset}) >= min_routes:
            shared_grams[gram] = rset

    if not shared_grams:
        return []

    def _gram_score(gram: tuple[str, ...]) -> float:
        rset = shared_grams[gram]
        rids = {rid for rid, _ in rset}
        trips = sum(active_surf_meta[rd][2] for rd in rset)
        return len(rids) * trips

    ordered_grams = sorted(shared_grams.keys(), key=_gram_score, reverse=True)
    raw_corridors: list[dict[str, Any]] = []

    for seed_gram in ordered_grams:
        core_set = shared_grams[seed_gram]
        path = list(seed_gram)
        min_keep = max(min_routes, int(math.ceil(0.7 * len({r for r, _ in core_set}))))
        active_set = set(core_set)

        while True:
            tail = tuple(path[-(min_shared_stops - 1) :])
            best_next: tuple[str, set[tuple[str, int]]] | None = None
            for cand_gram, cand_rset in shared_grams.items():
                if cand_gram[:-1] == tail and cand_gram[-1] not in path:
                    inter = active_set & cand_rset
                    if len({r for r, _ in inter}) >= min_keep:
                        if best_next is None or len(inter) > len(best_next[1]):
                            best_next = (cand_gram[-1], inter)
            if best_next is None:
                break
            path.append(best_next[0])
            active_set = best_next[1]

        while True:
            head = tuple(path[: min_shared_stops - 1])
            best_prev: tuple[str, set[tuple[str, int]]] | None = None
            for cand_gram, cand_rset in shared_grams.items():
                if cand_gram[1:] == head and cand_gram[0] not in path:
                    inter = active_set & cand_rset
                    if len({r for r, _ in inter}) >= min_keep:
                        if best_prev is None or len(inter) > len(best_prev[1]):
                            best_prev = (cand_gram[0], inter)
            if best_prev is None:
                break
            path.insert(0, best_prev[0])
            active_set = best_prev[1]

        mid_idx = max(0, (len(path) - min_shared_stops) // 2)
        mid_gram = tuple(path[mid_idx : mid_idx + min_shared_stops])
        full_rset = shared_grams.get(mid_gram, active_set)
        distinct_rids = sorted({rid for rid, _ in full_rset})
        if len(distinct_rids) < min_routes:
            continue

        total_trips = sum(active_surf_meta[rd][2] for rd in full_rset)
        score = len(distinct_rids) * total_trips * math.sqrt(len(path))
        raw_corridors.append(
            {
                "path": path,
                "path_set": set(path),
                "route_dirs": sorted(full_rset),
                "route_ids": distinct_rids,
                "score": score,
            }
        )

    raw_corridors.sort(key=lambda c: c["score"], reverse=True)
    selected_corridors: list[dict[str, Any]] = []
    for cand in raw_corridors:
        duplicate = False
        for kept in selected_corridors:
            stop_overlap = len(cand["path_set"] & kept["path_set"]) / max(
                min(len(cand["path_set"]), len(kept["path_set"])), 1
            )
            route_overlap = len(set(cand["route_ids"]) & set(kept["route_ids"])) / max(
                min(len(cand["route_ids"]), len(kept["route_ids"])), 1
            )
            if (stop_overlap >= 0.45 and route_overlap >= 0.45) or (route_overlap >= 0.80 and stop_overlap >= 0.20):
                duplicate = True
                break
        if not duplicate:
            selected_corridors.append(cand)
        if len(selected_corridors) >= max_corridors_per_window:
            break

    if not selected_corridors:
        return []

    anchor_codes = set()
    for c in selected_corridors:
        anchor_code = c["path"][len(c["path"]) // 2]
        c["anchor_code"] = anchor_code
        anchor_codes.add(anchor_code)

    con.execute("CREATE OR REPLACE TEMP TABLE corr_anchor_filter (physical_stop_code VARCHAR)")
    con.executemany("INSERT INTO corr_anchor_filter VALUES (?)", [(sc,) for sc in anchor_codes])

    min_t = min(w.start_sec for w in windows) - CORRIDOR_CUSHION_SEC
    max_t = max(w.end_sec for w in windows) + CORRIDOR_CUSHION_SEC

    dep_rows = con.execute(
        """
        SELECT
            st.physical_stop_code,
            st.route_id,
            st.direction_id,
            st.departure_sec
        FROM active_stop_times st
        JOIN corr_anchor_filter f ON f.physical_stop_code = st.physical_stop_code
        WHERE st.route_type != 1
          AND st.departure_sec BETWEEN ? AND ?
        ORDER BY st.physical_stop_code, st.route_id, st.direction_id, st.departure_sec
        """,
        [min_t, max_t],
    ).fetchall()

    dep_index: dict[tuple[str, str, int], list[int]] = defaultdict(list)
    for sc, rid, did, dep_s in dep_rows:
        dep_index[(str(sc), str(rid), int(did))].append(int(dep_s))

    all_corr_rids = sorted({rid for c in selected_corridors for rid in c["route_ids"]})
    max_dep_per_route: dict[str, int] = defaultdict(int)
    route_zone_map: dict[str, int] = {}
    for c_idx, c in enumerate(selected_corridors):
        ac = c["anchor_code"]
        for rid, did in c["route_dirs"]:
            route_zone_map.setdefault(rid, c_idx)
            max_dep_per_route[rid] = max(max_dep_per_route[rid], len(dep_index.get((ac, rid, did), [])))

    eff_scenarios = 1 if etl.calibration_mode == "schedule_only" else audit_scenarios
    delay_tensors = generate_correlated_route_delays(
        route_ids=all_corr_rids,
        route_priors=etl.route_delay_priors,
        trip_counts=max_dep_per_route,
        route_zone_map=route_zone_map,
        n_scenarios=eff_scenarios,
        seed=seed,
    )

    results: list[CorridorAuditEntry] = []
    for idx, c in enumerate(selected_corridors, start=1):
        path = c["path"]
        ac = c["anchor_code"]
        a_info = code_info.get(ac, {"stop_id": ac, "bg": ac, "en": ac, "lat": 42.6977, "lon": 23.3219})
        start_info = code_info.get(path[0], {"bg": path[0], "en": path[0]})
        end_info = code_info.get(path[-1], {"bg": path[-1], "en": path[-1]})

        names_bg = [code_info.get(sc, {"bg": sc})["bg"] for sc in path]
        names_en = [code_info.get(sc, {"en": sc})["en"] for sc in path]
        cname_bg = f"{start_info['bg']} → {end_info['bg']}"
        cname_en = f"{start_info['en']} → {end_info['en']}"

        for w in windows:
            per_route_buf: dict[str, list[int]] = {}
            per_route_in_win: list[int] = []
            r_shorts: list[str] = []
            r_labels: list[str] = []
            r_modes = []
            r_ids_active: list[str] = []

            seen_rid: set[str] = set()
            for rid, did in c["route_dirs"]:
                if rid in seen_rid:
                    continue
                all_deps = dep_index.get((ac, rid, did), [])
                in_win = [t for t in all_deps if w.start_sec <= t <= w.end_sec]
                buf = [t for t in all_deps if (w.start_sec - CORRIDOR_CUSHION_SEC) <= t <= (w.end_sec + CORRIDOR_CUSHION_SEC)]
                if len(in_win) < 2:
                    continue
                seen_rid.add(rid)
                per_route_buf[rid] = buf
                per_route_in_win.extend(in_win)
                short_name, rtype, _ = active_surf_meta[(rid, did)]
                r_ids_active.append(rid)
                r_shorts.append(short_name)
                r_labels.append(format_route_label(short_name, rtype))
                r_modes.append(route_type_to_mode(rtype))

            if len(r_ids_active) < min_routes or len(per_route_in_win) < 6:
                continue

            sched_stats = compute_corridor_ewt_1d(np.asarray(per_route_in_win, dtype=np.float64))

            times_list = [np.asarray(per_route_buf[rid], dtype=np.float32) for rid in r_ids_active]
            delays_list = [delay_tensors[rid][: len(per_route_buf[rid]), :] for rid in r_ids_active]
            shifts_list = [0.0] * len(r_ids_active)
            stoch_ewt, _stoch_clump, stoch_max_gap = compute_stochastic_corridor_ewt(
                per_route_times_s=times_list,
                per_route_delays=delays_list,
                per_route_shifts_s=shifts_list,
                window_start_s=float(w.start_sec),
                window_end_s=float(w.end_sec),
            )

            deps_per_hr = len(per_route_in_win) / (w.duration_sec / 3600.0)
            avg_crowd = float(
                np.mean(
                    [
                        etl.route_delay_priors[rid].crowding_multiplier
                        if rid in etl.route_delay_priors
                        else 1.0
                        for rid in r_ids_active
                    ]
                )
            )
            corr_weight = deps_per_hr * avg_crowd * math.sqrt(len(path) / 4.0)

            results.append(
                CorridorAuditEntry(
                    corridor_id=f"CORR_{idx:02d}_{w.name}",
                    corridor_name_bg=cname_bg,
                    corridor_name_en=cname_en,
                    window=w.name,
                    anchor_stop_code=ac,
                    anchor_stop_id=a_info["stop_id"],
                    anchor_stop_name_bg=a_info["bg"],
                    anchor_stop_name_en=a_info["en"],
                    anchor_lat=round(a_info["lat"], 6),
                    anchor_lon=round(a_info["lon"], 6),
                    shared_stop_codes=path,
                    shared_stop_names_bg=names_bg,
                    shared_stop_names_en=names_en,
                    shared_stop_count=len(path),
                    route_ids=r_ids_active,
                    route_short_names=r_shorts,
                    route_labels=r_labels,
                    modes=r_modes,
                    total_departures=len(per_route_in_win),
                    mean_combined_headway_s=round(sched_stats.mean_headway_s, 1),
                    ideal_wait_s=round(sched_stats.ideal_wait_s, 1),
                    scheduled_actual_wait_s=round(sched_stats.actual_wait_s, 1),
                    scheduled_ewt_s=round(sched_stats.ewt_s, 1),
                    stochastic_ewt_s=round(stoch_ewt, 1),
                    clumping_index=round(sched_stats.clumping_index, 4),
                    bunching_events=sched_stats.bunching_events,
                    max_gap_s=round(max(sched_stats.max_gap_s, stoch_max_gap), 1),
                    importance_weight=round(corr_weight, 3),
                    per_route_departures_s=per_route_buf,
                )
            )

    results.sort(key=lambda c: c.importance_weight * (c.scheduled_ewt_s + 30.0), reverse=True)
    return results


def run_full_audit(
    con: duckdb.DuckDBPyConnection,
    etl: ETLResult,
    service_date_iso: str,
    date_resolution_note: str,
    windows: tuple[RushWindow, ...] = DEFAULT_RUSH_WINDOWS,
    audit_scenarios: int = 250,
    max_transfers: int = 260,
    max_corridors_per_window: int = 18,
) -> AuditResult:
    """Run complete Module 2 transfer & joint-corridor audit on active Sofia schedule."""
    counts = con.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM active_trips),
            (SELECT COUNT(DISTINCT route_id) FROM active_trips)
        """
    ).fetchall()[0]
    win_clauses = " OR ".join(
        f"(departure_sec BETWEEN {w.start_sec} AND {w.end_sec})" for w in windows
    )
    rush_surf_cnt = int(
        con.execute(
            f"SELECT COUNT(DISTINCT route_id) FROM active_stop_times WHERE route_type != 1 AND ({win_clauses})"
        ).fetchall()[0][0]
    )

    hubs, stop_to_hub = _discover_hubs(con, windows)
    route_seqs, route_orients = _load_route_stop_sequences(con)

    transfers, hub_summaries = audit_transfers(
        con=con,
        etl=etl,
        windows=windows,
        hubs=hubs,
        stop_to_hub=stop_to_hub,
        route_seqs=route_seqs,
        route_orients=route_orients,
        audit_scenarios=audit_scenarios,
        max_transfers=max_transfers,
    )
    corridors = audit_corridors(
        con=con,
        etl=etl,
        windows=windows,
        route_seqs=route_seqs,
        max_corridors_per_window=max_corridors_per_window,
        audit_scenarios=audit_scenarios,
    )

    w_t = sum(t.importance_weight for t in transfers) or 1.0
    w_c = sum(c.importance_weight for c in corridors) or 1.0
    root_cause_counts: dict[str, int] = defaultdict(int)
    for t in transfers:
        root_cause_counts[t.root_cause] += 1

    summary_metrics = {
        "hubs_audited": len(hub_summaries),
        "metro_hubs_audited": sum(1 for h in hub_summaries if h.is_metro_hub),
        "transfer_pairs_audited": len(transfers),
        "metro_surface_pairs": sum(1 for t in transfers if t.from_route_type == 1 or t.to_route_type == 1),
        "surface_surface_pairs": sum(1 for t in transfers if t.from_route_type != 1 and t.to_route_type != 1),
        "corridors_audited": len(corridors),
        "weighted_scheduled_wait_s": round(
            sum(t.importance_weight * t.scheduled_mean_wait_s for t in transfers) / w_t, 1
        ),
        "weighted_stochastic_mean_wait_s": round(
            sum(t.importance_weight * t.stochastic_mean_wait_s for t in transfers) / w_t, 1
        ),
        "weighted_stochastic_p90_wait_s": round(
            sum(t.importance_weight * t.stochastic_p90_wait_s for t in transfers) / w_t, 1
        ),
        "weighted_tail_miss_10m_rate": round(
            sum(t.importance_weight * t.tail_miss_10m_rate for t in transfers) / w_t, 4
        ),
        "weighted_near_miss_rate": round(
            sum(t.importance_weight * t.near_miss_rate for t in transfers) / w_t, 4
        ),
        "weighted_scheduled_corridor_ewt_s": round(
            sum(c.importance_weight * c.scheduled_ewt_s for c in corridors) / w_c, 1
        ),
        "weighted_stochastic_corridor_ewt_s": round(
            sum(c.importance_weight * c.stochastic_ewt_s for c in corridors) / w_c, 1
        ),
        "weighted_corridor_clumping_index": round(
            sum(c.importance_weight * c.clumping_index for c in corridors) / w_c, 4
        ),
        "root_cause_breakdown": dict(root_cause_counts),
    }

    return AuditResult(
        service_date=service_date_iso,
        date_resolution_note=date_resolution_note,
        calibration_mode=etl.calibration_mode,
        active_trips_total=int(counts[0]),
        active_routes_total=int(counts[1]),
        active_surface_routes_rush=rush_surf_cnt,
        windows=list(windows),
        hubs=hub_summaries,
        transfers=transfers,
        corridors=corridors,
        summary_metrics=summary_metrics,
    )
