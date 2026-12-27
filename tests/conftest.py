"""Shared pytest fixtures creating a standalone realistic mini-Sofia GTFS & RT dataset."""

from __future__ import annotations

import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sofia_optimizer.gtfs_utils import format_gtfs_time


def _write_mini_sofia_gtfs(zip_path: Path) -> None:
    """Create a realistic mini-Sofia GTFS zip with intentional transfer misalignment & corridor bunching.

    Network topology:
      - Metro M2 (route_type=1, fixed 6-min headway 07:00..20:30) stops at M209 (NDK) & M212 (Vitosha).
      - Bus 72 (route_type=3, 12-min headway, intentionally misaligned at NDK + bunched with Trolley 9!)
      - Trolley 9 (route_type=11, 12-min headway, shares 4 consecutive stop_codes with Bus 72 —
        intentionally departing 30 seconds behind Bus 72 so baseline corridor clumping & EWT are high!).
      - Tram 7 (route_type=0, 12-min headway, intentionally misaligned at NDK with Metro M2!).
      - calendar_dates.txt has:
          * 20261227 (Sun, reduced holiday schedule)
          * 20270101 (Fri, reduced holiday schedule)
          * 20270104 (Mon, full normal weekday schedule — auto-weekday MUST pick this!)
    """
    stops_csv = "\n".join(
        [
            "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,parent_station,stop_timezone,level_id",
            "M209,M209,НАЦИОНАЛЕН ДВОРЕЦ НА КУЛТУРАТА,,42.68788,23.31897,0,M209St,,",
            "M212,M212,ВИТОША,,42.65931,23.31646,0,M212St,,",
            "A0328,0328,НДК,,42.68810,23.31930,0,,,",
            "TB0328,0328,НДК,,42.68810,23.31930,0,,,",
            "TM0328,0328,НДК,,42.68820,23.31940,0,,,",
            "A0401,0401,БУЛ. ВИТОША,,42.68400,23.31700,0,,,",
            "TB0401,0401,БУЛ. ВИТОША,,42.68400,23.31700,0,,,",
            "A0402,0402,БУЛ. БЪЛГАРИЯ,,42.67900,23.31400,0,,,",
            "TB0402,0402,БУЛ. БЪЛГАРИЯ,,42.67900,23.31400,0,,,",
            "A0403,0403,ПЛ. ОРЛОВ МОСТ,,42.69050,23.33610,0,,,",
            "TB0403,0403,ПЛ. ОРЛОВ МОСТ,,42.69050,23.33610,0,,,",
            "TM0501,0501,КВ. БОЯНА,,42.65500,23.27500,0,,,",
            "TM0502,0502,ПЛ. МАКЕДОНИЯ,,42.69400,23.31600,0,,,",
        ]
    )

    translations_csv = "\n".join(
        [
            "table_name,field_name,language,translation,record_id,record_sub_id,field_value",
            "stops,stop_name,en,NATIONAL PALACE OF CULTURE,,,НАЦИОНАЛЕН ДВОРЕЦ НА КУЛТУРАТА",
            "stops,stop_name,en,VITOSHA,,,ВИТОША",
            "stops,stop_name,en,NDK,,,НДК",
            "stops,stop_name,en,BUL. VITOSHA,,,БУЛ. ВИТОША",
            "stops,stop_name,en,BUL. BULGARIA,,,БУЛ. БЪЛГАРИЯ",
            "stops,stop_name,en,PL. ORLOV MOST,,,ПЛ. ОРЛОВ МОСТ",
            "stops,stop_name,en,KV. BOYANA,,,КВ. БОЯНА",
            "stops,stop_name,en,PL. MAKEDONIYA,,,ПЛ. МАКЕДОНИЯ",
        ]
    )

    routes_csv = "\n".join(
        [
            "route_id,agency_id,route_short_name,route_long_name,route_desc,route_type,route_url,route_color,route_text_color",
            "M2,A,M2,Витоша - Обеля,,1,,0055AA,FFFFFF",
            "A72,A,72,НДК - Орлов мост,,3,,BE1E2D,FFFFFF",
            "TB9,A,9,НДК - Орлов мост,,11,,0077CC,FFFFFF",
            "TM7,A,7,Бояна - Македония,,0,,F7941D,000000",
        ]
    )

    transfers_csv = "\n".join(
        [
            "from_stop_id,to_stop_id,from_route_id,to_route_id,from_trip_id,to_trip_id,transfer_type,min_transfer_time",
            "M209,A0328,,,,,2,90",
            "A0328,M209,,,,,2,90",
            "M209,TB0328,,,,,2,90",
            "TB0328,M209,,,,,2,90",
            "M209,TM0328,,,,,2,90",
            "TM0328,M209,,,,,2,90",
            "A0328,TM0328,,,,,2,45",
            "TM0328,A0328,,,,,2,45",
            "TB0328,TM0328,,,,,2,45",
            "TM0328,TB0328,,,,,2,45",
        ]
    )

    calendar_dates_csv = "\n".join(
        [
            "service_id,date,exception_type",
            "HOL,20261227,1",
            "HOL,20270101,1",
            "WD,20270104,1",
            "WD,20270105,1",
        ]
    )

    trips_rows = [
        "trip_id,route_id,service_id,trip_headsign,trip_short_name,direction_id,block_id,shape_id"
    ]
    st_rows = [
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence,stop_headsign,pickup_type,drop_off_type,timepoint"
    ]

    def add_trip(
        tid: str,
        rid: str,
        sid: str,
        headsign: str,
        block_id: str,
        shape_id: str,
        stop_times: list[tuple[str, int]],
    ) -> None:
        # Leave direction_id intentionally blank (just like real Sofia GTFS!)
        trips_rows.append(f"{tid},{rid},{sid},{headsign},,,{block_id},{shape_id}")
        for seq, (stop_id, t_s) in enumerate(stop_times, start=1):
            ts = format_gtfs_time(t_s)
            st_rows.append(f"{tid},{ts},{ts},{stop_id},{seq},,,,0")

    # Holiday schedule (fewer trips)
    for i in range(6):
        t0 = 8 * 3600 + i * 1200
        add_trip(f"HOL_M2_{i}", "M2", "HOL", "ВИТОША", f"BM2H{i%2}", "M2_0", [("M209", t0), ("M212", t0 + 360)])
        add_trip(f"HOL_A72_{i}", "A72", "HOL", "ОРЛОВ МОСТ", f"BA72H{i%2}", "A72_0", [("A0328", t0 + 60), ("A0401", t0 + 240), ("A0402", t0 + 420), ("A0403", t0 + 600)])

    # Full normal weekday schedule (07:00 .. 20:20, covering AM 07:30-09:30 & PM 17:00-19:30)
    # Metro M2: every 6 min (360s) starting at 07:00:00
    m2_idx = 0
    for t0 in range(7 * 3600, 20 * 3600 + 1800, 360):
        blk = f"BM2_{m2_idx % 4}"
        add_trip(f"WD_M2_0_{m2_idx}", "M2", "WD", "ВИТОША", blk, "M2_0", [("M209", t0), ("M212", t0 + 360)])
        m2_idx += 1

    # Bus 72: every 12 min (720s), intentionally departs NDK (A0328) at M2 + 60s
    # Since walk_s = 90s, Metro riders arrive at M2 + 90s and MISS Bus 72 by 30 seconds -> ~11.5 min wait!
    # Also Bus 72 and Trolley 9 share corridor [0328 -> 0401 -> 0402 -> 0403] departing 30s apart (horrible clumping!).
    a72_idx = 0
    for t0 in range(7 * 3600, 20 * 3600 + 1800, 720):
        blk = f"BA72_{a72_idx % 3}"
        dep = t0 + 60
        add_trip(
            f"WD_A72_0_{a72_idx}",
            "A72",
            "WD",
            "ОРЛОВ МОСТ",
            blk,
            "A72_0",
            [("A0328", dep), ("A0401", dep + 180), ("A0402", dep + 360), ("A0403", dep + 540)],
        )
        # Return trip in same block after 10 min layover
        ret = dep + 540 + 600
        add_trip(
            f"WD_A72_1_{a72_idx}",
            "A72",
            "WD",
            "НДК",
            blk,
            "A72_1",
            [("A0403", ret), ("A0402", ret + 180), ("A0401", ret + 360), ("A0328", ret + 540)],
        )
        a72_idx += 1

    # Trolley 9: every 12 min (720s), bunched 30s behind Bus 72 (dep = t0 + 90, but with delay misses M2 too!)
    tb9_idx = 0
    for t0 in range(7 * 3600, 20 * 3600 + 1800, 720):
        blk = f"BTB9_{tb9_idx % 3}"
        dep = t0 + 75
        add_trip(
            f"WD_TB9_0_{tb9_idx}",
            "TB9",
            "WD",
            "ОРЛОВ МОСТ",
            blk,
            "TB9_0",
            [("TB0328", dep), ("TB0401", dep + 180), ("TB0402", dep + 360), ("TB0403", dep + 540)],
        )
        tb9_idx += 1

    # Tram 7: every 12 min (720s), intentionally arrives at NDK right after Metro leaves
    # and departs NDK 45s BEFORE Metro riders reach the tram stop!
    tm7_idx = 0
    for t0 in range(7 * 3600, 20 * 3600 + 1800, 720):
        blk = f"BTM7_{tm7_idx % 3}"
        dep_ndk = t0 + 45
        add_trip(
            f"WD_TM7_0_{tm7_idx}",
            "TM7",
            "WD",
            "ПЛ. МАКЕДОНИЯ",
            blk,
            "TM7_0",
            [("TM0501", dep_ndk - 300), ("TM0328", dep_ndk), ("TM0502", dep_ndk + 240)],
        )
        tm7_idx += 1

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("stops.txt", stops_csv)
        zf.writestr("translations.txt", translations_csv)
        zf.writestr("routes.txt", routes_csv)
        zf.writestr("transfers.txt", transfers_csv)
        zf.writestr("calendar_dates.txt", calendar_dates_csv)
        zf.writestr("trips.txt", "\n".join(trips_rows))
        zf.writestr("stop_times.txt", "\n".join(st_rows))


def _write_mini_rt_parquet(data_dir: Path) -> None:
    """Create tiny synthetic GTFS-RT Parquet files matching sofia-transit-collector schemas."""
    utc_ts = pa.timestamp("us", tz="UTC")
    vp_schema = pa.schema(
        [
            pa.field("fetch_ts_utc", utc_ts, nullable=False),
            pa.field("feed_ts_utc", utc_ts, nullable=True),
            pa.field("service_date", pa.string(), nullable=False),
            pa.field("entity_id", pa.string(), nullable=False),
            pa.field("is_deleted", pa.bool_(), nullable=False),
            pa.field("trip_id", pa.string(), nullable=True),
            pa.field("route_id", pa.string(), nullable=True),
            pa.field("vehicle_id", pa.string(), nullable=True),
            pa.field("latitude", pa.float64(), nullable=True),
            pa.field("longitude", pa.float64(), nullable=True),
            pa.field("speed", pa.float32(), nullable=True),
            pa.field("stop_id", pa.string(), nullable=True),
            pa.field("current_status", pa.string(), nullable=True),
            pa.field("current_status_id", pa.int32(), nullable=True),
            pa.field("vehicle_ts_utc", utc_ts, nullable=True),
            pa.field("congestion_level", pa.string(), nullable=True),
            pa.field("congestion_level_id", pa.int32(), nullable=True),
            pa.field("occupancy_status", pa.string(), nullable=True),
            pa.field("occupancy_status_id", pa.int32(), nullable=True),
            pa.field("occupancy_percentage", pa.int32(), nullable=True),
        ]
    )

    # 2026-12-27 08:01:00 Europe/Sofia (UTC+2) == 2026-12-27 06:01:00 UTC
    base_utc = datetime(2026, 12, 27, 6, 1, 0, tzinfo=timezone.utc)
    vp_records = [
        {
            "fetch_ts_utc": base_utc,
            "feed_ts_utc": base_utc,
            "service_date": "2026-12-27",
            "entity_id": "v1",
            "is_deleted": False,
            "trip_id": "HOL_A72_0",
            "route_id": "A72",
            "vehicle_id": "BUS1",
            "latitude": 42.6881,
            "longitude": 23.3193,
            "speed": 18.0,
            "stop_id": "A0328",
            "current_status": "STOPPED_AT",
            "current_status_id": 1,
            "vehicle_ts_utc": base_utc + timedelta(seconds=60),  # +60s delay vs 08:01:00
            "congestion_level": "CONGESTION",
            "congestion_level_id": 3,
            "occupancy_status": "STANDING_ROOM_ONLY",
            "occupancy_status_id": 3,
            "occupancy_percentage": None,
        },
        {
            "fetch_ts_utc": base_utc + timedelta(seconds=30),
            "feed_ts_utc": base_utc + timedelta(seconds=30),
            "service_date": "2026-12-27",
            "entity_id": "v1",
            "is_deleted": False,
            "trip_id": "HOL_A72_0",
            "route_id": "A72",
            "vehicle_id": "BUS1",
            "latitude": 42.6840,
            "longitude": 23.3170,
            "speed": 22.0,
            "stop_id": "A0401",
            "current_status": "IN_TRANSIT_TO",
            "current_status_id": 2,
            "vehicle_ts_utc": base_utc + timedelta(seconds=240),
            "congestion_level": "RUNNING_SMOOTHLY",
            "congestion_level_id": 1,
            "occupancy_status": "FEW_SEATS_AVAILABLE",
            "occupancy_status_id": 2,
            "occupancy_percentage": None,
        },
    ]
    vp_dir = data_dir / "realtime/vehicle_positions/service_date=2026-12-27/hour=08"
    vp_dir.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(vp_records, schema=vp_schema), vp_dir / "vp.parquet")

    tu_schema = pa.schema(
        [
            pa.field("fetch_ts_utc", utc_ts, nullable=False),
            pa.field("feed_ts_utc", utc_ts, nullable=True),
            pa.field("service_date", pa.string(), nullable=False),
            pa.field("entity_id", pa.string(), nullable=False),
            pa.field("is_deleted", pa.bool_(), nullable=False),
            pa.field("trip_id", pa.string(), nullable=True),
            pa.field("route_id", pa.string(), nullable=True),
            pa.field("stop_id", pa.string(), nullable=True),
            pa.field("arrival_time_utc", utc_ts, nullable=True),
            pa.field("departure_time_utc", utc_ts, nullable=True),
        ]
    )
    tu_records = [
        # Valid fallback prediction (+90s delay at A0401; sched is 08:04:00 = 06:04:00 UTC)
        {
            "fetch_ts_utc": base_utc,
            "feed_ts_utc": base_utc,
            "service_date": "2026-12-27",
            "entity_id": "tu1",
            "is_deleted": False,
            "trip_id": "HOL_A72_0",
            "route_id": "A72",
            "stop_id": "A0401",
            "arrival_time_utc": datetime(2026, 12, 27, 6, 5, 30, tzinfo=timezone.utc),
            "departure_time_utc": datetime(2026, 12, 27, 6, 5, 30, tzinfo=timezone.utc),
        },
        # Outlier > 180 min (+4 hours) MUST be filtered out!
        {
            "fetch_ts_utc": base_utc,
            "feed_ts_utc": base_utc,
            "service_date": "2026-12-27",
            "entity_id": "tu2",
            "is_deleted": False,
            "trip_id": "HOL_A72_0",
            "route_id": "A72",
            "stop_id": "A0402",
            "arrival_time_utc": datetime(2026, 12, 27, 10, 30, 0, tzinfo=timezone.utc),
            "departure_time_utc": datetime(2026, 12, 27, 10, 30, 0, tzinfo=timezone.utc),
        },
    ]
    tu_dir = data_dir / "realtime/trip_updates/service_date=2026-12-27/hour=08"
    tu_dir.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(tu_records, schema=tu_schema), tu_dir / "tu.parquet")


@pytest.fixture()
def mini_sofia_data_dir(tmp_path: Path) -> Path:
    """Return a standalone collector-style data directory with mini-Sofia GTFS & RT Parquet."""
    data_dir = tmp_path / "mini_sofia"
    _write_mini_sofia_gtfs(data_dir / "static/2026-12-27/gtfs.zip")
    _write_mini_rt_parquet(data_dir)
    return data_dir
