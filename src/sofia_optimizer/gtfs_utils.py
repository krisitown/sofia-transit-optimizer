"""GTFS loading, time parsing, weekday resolution, and Sofia-specific utilities."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.csv as pa_csv

from sofia_optimizer.models import ModeName

SOFIA_TIMEZONE = "Europe/Sofia"

ROUTE_TYPE_TO_MODE: dict[int, ModeName] = {
    0: "Tram",
    1: "Metro",
    3: "Bus",
    11: "Trolleybus",
}

MODE_CAPACITY_WEIGHT: dict[int, float] = {
    1: 4.0,   # Metro
    0: 1.8,   # Tram
    11: 1.3,  # Trolleybus
    3: 1.0,   # Bus
}

# Explicit string column overrides so PyArrow never strips leading zeros (e.g. stop_code '0328').
GTFS_STRING_COLUMNS: dict[str, tuple[str, ...]] = {
    "agency": ("agency_id", "agency_name", "agency_url", "agency_timezone"),
    "stops": ("stop_id", "stop_code", "stop_name", "stop_desc", "parent_station", "stop_timezone", "level_id"),
    "routes": ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc", "route_color", "route_text_color"),
    "trips": ("trip_id", "route_id", "service_id", "trip_headsign", "trip_short_name", "direction_id", "block_id", "shape_id"),
    "stop_times": ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_headsign"),
    "calendar_dates": ("service_id", "date"),
    "transfers": ("from_stop_id", "to_stop_id", "from_route_id", "to_route_id", "from_trip_id", "to_trip_id"),
    "translations": ("table_name", "field_name", "language", "translation", "record_id", "record_sub_id", "field_value"),
    "feed_info": ("feed_publisher_name", "feed_lang", "feed_start_date", "feed_end_date", "feed_version"),
}

CORE_GTFS_TABLES: tuple[str, ...] = (
    "stops",
    "routes",
    "trips",
    "stop_times",
    "calendar_dates",
    "transfers",
)


def route_type_to_mode(route_type: int | None) -> ModeName:
    """Map GTFS route_type integer to human-readable Sofia transit mode."""
    if route_type is None:
        return "Other"
    return ROUTE_TYPE_TO_MODE.get(int(route_type), "Other")


def format_route_label(route_short_name: str, route_type: int) -> str:
    """Build an unambiguous Sofia route label (e.g. 'Tram 7', 'Bus 72', 'Trolley 9', 'Metro M2')."""
    mode = route_type_to_mode(route_type)
    prefix = "Trolley" if mode == "Trolleybus" else mode
    short = (route_short_name or "").strip()
    if mode == "Metro" and short.upper().startswith("M"):
        return f"Metro {short}"
    return f"{prefix} {short}".strip()


def parse_gtfs_time(time_str: str | None) -> int:
    """Parse GTFS HH:MM:SS (supporting hours >= 24) to seconds since service-day midnight."""
    if not time_str:
        raise ValueError("Empty GTFS time string")
    parts = time_str.strip().split(":")
    if len(parts) != 3:
        raise ValueError(f"Invalid GTFS time string: {time_str!r}")
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])


def format_gtfs_time(total_seconds: int) -> str:
    """Format integer seconds since service-day midnight back to GTFS HH:MM:SS (supports >=24h)."""
    sec = max(0, int(round(total_seconds)))
    hours, rem = divmod(sec, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_gtfs_date(service_date: str) -> str:
    """Normalize 'YYYY-MM-DD' or 'YYYYMMDD' to GTFS 'YYYYMMDD'."""
    cleaned = service_date.strip().replace("-", "")
    if len(cleaned) != 8 or not cleaned.isdigit():
        raise ValueError(f"Invalid service date: {service_date!r}")
    return cleaned


def format_iso_date(gtfs_date: str) -> str:
    """Normalize 'YYYYMMDD' or 'YYYY-MM-DD' to ISO 'YYYY-MM-DD'."""
    cleaned = gtfs_date.strip().replace("-", "")
    if len(cleaned) != 8 or not cleaned.isdigit():
        raise ValueError(f"Invalid GTFS date: {gtfs_date!r}")
    return f"{cleaned[:4]}-{cleaned[4:6]}-{cleaned[6:8]}"


def find_static_gtfs_zip(
    data_dir: Path | None = None,
    gtfs_zip: Path | None = None,
    preferred_snapshot_date: str | None = None,
) -> tuple[Path, str | None]:
    """Locate static gtfs.zip from an explicit path or a collector data directory."""
    if gtfs_zip is not None:
        resolved = gtfs_zip.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"GTFS zip not found: {resolved}")
        snap = resolved.parent.name if len(resolved.parent.name) == 10 else None
        return resolved, snap

    if data_dir is None:
        raise ValueError("Either data_dir or gtfs_zip must be provided")

    root = data_dir.expanduser().resolve()
    direct_zip = root / "gtfs.zip"
    if direct_zip.is_file():
        return direct_zip, None

    static_dir = root / "static"
    if not static_dir.is_dir():
        raise FileNotFoundError(f"No static/ directory or gtfs.zip found under {root}")

    if preferred_snapshot_date:
        cand = static_dir / preferred_snapshot_date / "gtfs.zip"
        if cand.is_file():
            return cand, preferred_snapshot_date

    candidates = sorted(
        (d for d in static_dir.iterdir() if d.is_dir() and (d / "gtfs.zip").is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError(f"No static/<YYYY-MM-DD>/gtfs.zip snapshots found under {static_dir}")
    best = candidates[0]
    return best / "gtfs.zip", best.name


def _read_gtfs_csv_table(zf: zipfile.ZipFile, table_name: str) -> pa.Table | None:
    member = f"{table_name}.txt"
    if member not in zf.namelist():
        return None
    str_cols = GTFS_STRING_COLUMNS.get(table_name, ())
    # Inspect header first so we only set column_types for columns actually present
    with zf.open(member, "r") as raw:
        header_line = raw.readline().decode("utf-8-sig").strip()
    present_cols = {c.strip() for c in header_line.split(",") if c.strip()}
    col_types = {c: pa.string() for c in str_cols if c in present_cols}
    with zf.open(member, "r") as raw:
        return pa_csv.read_csv(
            raw,
            convert_options=pa_csv.ConvertOptions(column_types=col_types),
        )


def load_gtfs_into_duckdb(
    con: duckdb.DuckDBPyConnection,
    gtfs_zip_path: Path,
    tables: tuple[str, ...] = (*CORE_GTFS_TABLES, "translations", "feed_info", "agency"),
) -> set[str]:
    """Load GTFS CSV members from gtfs.zip into an in-memory DuckDB connection as tables."""
    loaded: set[str] = set()
    with zipfile.ZipFile(gtfs_zip_path, "r") as zf:
        for table_name in tables:
            pa_tbl = _read_gtfs_csv_table(zf, table_name)
            if pa_tbl is None:
                continue
            tmp_view = f"__raw_{table_name}"
            con.register(tmp_view, pa_tbl)
            con.execute(f"CREATE OR REPLACE TABLE {table_name} AS SELECT * FROM {tmp_view}")
            con.unregister(tmp_view)
            loaded.add(table_name)

    # Build normalized helper views/tables
    if "stops" in loaded:
        if "translations" in loaded:
            con.execute(
                """
                CREATE OR REPLACE TABLE stop_translations_en AS
                SELECT field_value AS stop_name_bg, MIN(translation) AS stop_name_en
                FROM translations
                WHERE table_name = 'stops'
                  AND field_name = 'stop_name'
                  AND lower(language) = 'en'
                  AND field_value IS NOT NULL
                GROUP BY field_value
                """
            )
        else:
            con.execute(
                """
                CREATE OR REPLACE TABLE stop_translations_en (
                    stop_name_bg VARCHAR,
                    stop_name_en VARCHAR
                )
                """
            )

        con.execute(
            """
            CREATE OR REPLACE TABLE stops_enriched AS
            SELECT
                s.stop_id,
                COALESCE(NULLIF(trim(s.stop_code), ''), s.stop_id) AS physical_stop_code,
                COALESCE(s.stop_code, '') AS stop_code,
                COALESCE(s.stop_name, s.stop_id) AS stop_name_bg,
                COALESCE(tr.stop_name_en, s.stop_name, s.stop_id) AS stop_name_en,
                CAST(s.stop_lat AS DOUBLE) AS stop_lat,
                CAST(s.stop_lon AS DOUBLE) AS stop_lon,
                COALESCE(CAST(s.location_type AS INTEGER), 0) AS location_type,
                COALESCE(s.parent_station, '') AS parent_station
            FROM stops s
            LEFT JOIN stop_translations_en tr ON tr.stop_name_bg = s.stop_name
            """
        )

    return loaded


@dataclass(frozen=True, slots=True)
class ResolvedServiceDate:
    """Result of resolving a target service date against calendar_dates.txt."""

    service_date_iso: str
    service_date_gtfs: str
    active_trips: int
    active_routes: int
    note: str


def resolve_service_date(
    con: duckdb.DuckDBPyConnection,
    requested_date: str = "auto-weekday",
    snapshot_date: str | None = None,
) -> ResolvedServiceDate:
    """Resolve an explicit YYYY-MM-DD date or 'auto-weekday' against calendar_dates.txt.

    Sofia's static GTFS omits `calendar.txt` and encodes every active service date via
    `calendar_dates.txt` (`exception_type = 1`). When `requested_date == 'auto-weekday'`,
    this picks the earliest normal full weekday (Mon–Fri with active trips >= 95% of
    the peak weekday trip count) on or after `snapshot_date` (or earliest available if none).
    """
    rows = con.execute(
        """
        SELECT
            cd.date AS gtfs_date,
            COUNT(DISTINCT t.trip_id) AS active_trips,
            COUNT(DISTINCT t.route_id) AS active_routes
        FROM calendar_dates cd
        JOIN trips t ON t.service_id = cd.service_id
        WHERE CAST(cd.exception_type AS INTEGER) = 1
        GROUP BY cd.date
        ORDER BY cd.date
        """
    ).fetchall()

    if not rows:
        raise ValueError("No active service dates (exception_type=1) found in calendar_dates.txt")

    by_gtfs: dict[str, tuple[int, int]] = {}
    weekday_rows: list[tuple[str, date, int, int]] = []
    for raw_date, n_trips, n_routes in rows:
        gdate = format_gtfs_date(str(raw_date))
        dt = datetime.strptime(gdate, "%Y%m%d").date()
        by_gtfs[gdate] = (int(n_trips), int(n_routes))
        if dt.weekday() < 5:  # Mon–Fri
            weekday_rows.append((gdate, dt, int(n_trips), int(n_routes)))

    req = requested_date.strip().lower()
    if req != "auto-weekday":
        gdate = format_gtfs_date(requested_date)
        if gdate not in by_gtfs:
            avail_min = min(by_gtfs)
            avail_max = max(by_gtfs)
            raise ValueError(
                f"Service date {requested_date} not active in calendar_dates.txt "
                f"(available range: {format_iso_date(avail_min)}..{format_iso_date(avail_max)})"
            )
        trips_cnt, routes_cnt = by_gtfs[gdate]
        return ResolvedServiceDate(
            service_date_iso=format_iso_date(gdate),
            service_date_gtfs=gdate,
            active_trips=trips_cnt,
            active_routes=routes_cnt,
            note=f"Explicitly requested service date {format_iso_date(gdate)} ({trips_cnt:,} trips).",
        )

    if not weekday_rows:
        # Degenerate synthetic feed containing only weekend dates
        gdate, (trips_cnt, routes_cnt) = max(by_gtfs.items(), key=lambda kv: kv[1][0])
        return ResolvedServiceDate(
            service_date_iso=format_iso_date(gdate),
            service_date_gtfs=gdate,
            active_trips=trips_cnt,
            active_routes=routes_cnt,
            note=f"Fallback to peak service date {format_iso_date(gdate)} (no weekdays present).",
        )

    max_weekday_trips = max(r[2] for r in weekday_rows)
    normal_threshold = int(0.95 * max_weekday_trips)
    full_weekdays = [r for r in weekday_rows if r[2] >= normal_threshold]

    anchor_date: date | None = None
    if snapshot_date:
        try:
            anchor_date = datetime.strptime(format_gtfs_date(snapshot_date), "%Y%m%d").date()
        except ValueError:
            anchor_date = None

    chosen = None
    if anchor_date is not None:
        future_or_same = [r for r in full_weekdays if r[1] >= anchor_date]
        if future_or_same:
            chosen = future_or_same[0]
    if chosen is None:
        chosen = full_weekdays[0]

    gdate, dt, trips_cnt, routes_cnt = chosen
    iso = format_iso_date(gdate)
    dow_name = dt.strftime("%A")
    return ResolvedServiceDate(
        service_date_iso=iso,
        service_date_gtfs=gdate,
        active_trips=trips_cnt,
        active_routes=routes_cnt,
        note=(
            f"Auto-selected normal weekday {iso} ({dow_name}) with {trips_cnt:,} active trips "
            f"across {routes_cnt} routes (threshold >= {normal_threshold:,} = 95% of peak weekday {max_weekday_trips:,})."
        ),
    )


def materialize_active_schedule(
    con: duckdb.DuckDBPyConnection,
    service_date_gtfs: str,
) -> dict[str, int]:
    """Create temp/in-memory tables `active_trips` and `active_stop_times` for one service date.

    Automatically derives a deterministic integer `direction_id` (0, 1, ...) per route when
    Sofia's GTFS leaves `trips.direction_id` empty, based on canonical `shape_id` / `trip_headsign`
    frequency ordering.
    """
    con.execute(
        """
        CREATE OR REPLACE TABLE active_trips_raw AS
        SELECT
            t.trip_id,
            t.route_id,
            t.service_id,
            COALESCE(r.route_short_name, t.route_id) AS route_short_name,
            COALESCE(r.route_long_name, '') AS route_long_name,
            CAST(r.route_type AS INTEGER) AS route_type,
            COALESCE(NULLIF(trim(t.trip_headsign), ''), COALESCE(t.shape_id, '')) AS trip_headsign,
            NULLIF(trim(CAST(t.direction_id AS VARCHAR)), '') AS raw_direction_id,
            COALESCE(NULLIF(trim(t.block_id), ''), '') AS block_id,
            COALESCE(NULLIF(trim(t.shape_id), ''), COALESCE(NULLIF(trim(t.trip_headsign), ''), '0')) AS shape_key
        FROM trips t
        JOIN calendar_dates cd ON cd.service_id = t.service_id
        JOIN routes r ON r.route_id = t.route_id
        WHERE cd.date = ? AND CAST(cd.exception_type AS INTEGER) = 1
        """,
        [service_date_gtfs],
    )

    # Derive canonical direction_id when raw_direction_id is absent.
    # For each route, rank distinct shape_key values (top-2 most frequent shapes get 0 and 1,
    # ordered deterministically by shape_key so direction 0/1 is stable across runs).
    con.execute(
        """
        CREATE OR REPLACE TABLE route_direction_map AS
        WITH shape_counts AS (
            SELECT route_id, shape_key, COUNT(*) AS n_trips
            FROM active_trips_raw
            GROUP BY route_id, shape_key
        ),
        ranked AS (
            SELECT
                route_id,
                shape_key,
                ROW_NUMBER() OVER (
                    PARTITION BY route_id
                    ORDER BY n_trips DESC, shape_key ASC
                ) - 1 AS derived_dir
            FROM shape_counts
        )
        SELECT route_id, shape_key, derived_dir FROM ranked
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TABLE active_trips AS
        SELECT
            a.trip_id,
            a.route_id,
            a.service_id,
            a.route_short_name,
            a.route_long_name,
            a.route_type,
            a.trip_headsign,
            CASE
                WHEN a.raw_direction_id IS NOT NULL AND regexp_matches(a.raw_direction_id, '^[0-9]+$')
                    THEN CAST(a.raw_direction_id AS INTEGER)
                ELSE m.derived_dir
            END AS direction_id,
            a.block_id,
            a.shape_key AS shape_id
        FROM active_trips_raw a
        JOIN route_direction_map m
          ON m.route_id = a.route_id AND m.shape_key = a.shape_key
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TABLE active_stop_times AS
        SELECT
            st.trip_id,
            a.route_id,
            a.route_short_name,
            a.route_type,
            a.direction_id,
            a.trip_headsign,
            a.block_id,
            st.stop_id,
            s.physical_stop_code,
            s.stop_name_bg,
            s.stop_name_en,
            s.stop_lat,
            s.stop_lon,
            CAST(st.stop_sequence AS INTEGER) AS stop_sequence,
            CAST(split_part(st.arrival_time, ':', 1) AS INTEGER) * 3600
              + CAST(split_part(st.arrival_time, ':', 2) AS INTEGER) * 60
              + CAST(split_part(st.arrival_time, ':', 3) AS INTEGER) AS arrival_sec,
            CAST(split_part(st.departure_time, ':', 1) AS INTEGER) * 3600
              + CAST(split_part(st.departure_time, ':', 2) AS INTEGER) * 60
              + CAST(split_part(st.departure_time, ':', 3) AS INTEGER) AS departure_sec
        FROM stop_times st
        JOIN active_trips a ON a.trip_id = st.trip_id
        JOIN stops_enriched s ON s.stop_id = st.stop_id
        """
    )

    counts = con.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM active_trips) AS n_trips,
            (SELECT COUNT(DISTINCT route_id) FROM active_trips) AS n_routes,
            (SELECT COUNT(*) FROM active_stop_times) AS n_stop_times
        """
    ).fetchall()[0]
    return {
        "active_trips": int(counts[0]),
        "active_routes": int(counts[1]),
        "active_stop_times": int(counts[2]),
    }


def compute_haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Fast haversine ground distance in meters."""
    import math

    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))
