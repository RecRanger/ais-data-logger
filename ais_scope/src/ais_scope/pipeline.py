"""
Core pipeline: stream a JSONL file of decoded AIS messages, classify each
message, filter by bounding box / time window, and aggregate into a compact
structure the bundled Leaflet viewer can render.

Kept free of CLI/argument-parsing concerns so it can be imported and tested
on its own; see `ais_scope.cli` for the command-line entry point.
"""
from __future__ import annotations

import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import orjson
import polars as pl
from loguru import logger

# --------------------------------------------------------------------------- #
# Ship-type code -> human category, per ITU-R M.1371 / AIS Type field ranges
# --------------------------------------------------------------------------- #
def ship_type_category(code: Optional[int]) -> str:
    if code is None:
        return "Unknown"
    try:
        code = int(code)
    except (TypeError, ValueError):
        return "Unknown"
    if code == 0:
        return "Unknown"
    if 20 <= code <= 29:
        return "Wing in Ground"
    if code == 30:
        return "Fishing"
    if code in (31, 32):
        return "Towing"
    if code == 33:
        return "Dredging"
    if code == 34:
        return "Diving Ops"
    if code == 35:
        return "Military"
    if code == 36:
        return "Sailing"
    if code == 37:
        return "Pleasure Craft"
    if 40 <= code <= 49:
        return "High-Speed Craft"
    if code == 50:
        return "Pilot Vessel"
    if code == 51:
        return "SAR Vessel"
    if code == 52:
        return "Tug"
    if code == 53:
        return "Port Tender"
    if code == 55:
        return "Law Enforcement"
    if 60 <= code <= 69:
        return "Passenger"
    if 70 <= code <= 79:
        return "Cargo"
    if 80 <= code <= 89:
        return "Tanker"
    if 90 <= code <= 99:
        return "Other"
    return "Unknown"


def parse_ts(raw: Optional[str]) -> Optional[float]:
    """Parse '2026-07-04 17:49:46.429056436 +0000 UTC' -> epoch seconds (float)."""
    if not raw:
        return None
    try:
        main = raw.split(" +", 1)[0].split(" -", 1)[0]
        if "." in main:
            date_part, frac = main.split(".", 1)
            frac6 = (frac + "000000")[:6]
            dt = datetime.strptime(f"{date_part}.{frac6}", "%Y-%m-%d %H:%M:%S.%f")
        else:
            dt = datetime.strptime(main, "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def clean_name(name: Optional[str]) -> Optional[str]:
    if name is None:
        return None
    name = name.strip()
    return name if name else None


TRACK_SCHEMA = {
    "mmsi": pl.Int64,
    "name": pl.Utf8,
    "msg_type": pl.Utf8,
    "ts": pl.Float64,
    "lat": pl.Float64,
    "lon": pl.Float64,
    "sog": pl.Float64,
    "cog": pl.Float64,
    "heading": pl.Float64,
    "nav_status": pl.Int64,
}

STATIC_SCHEMA = {
    "mmsi": pl.Int64,
    "ts": pl.Float64,
    "name": pl.Utf8,
    "callsign": pl.Utf8,
    "destination": pl.Utf8,
    "ship_type_code": pl.Int64,
    "length_m": pl.Int64,
    "beam_m": pl.Int64,
    "draught_m": pl.Float64,
    "imo": pl.Int64,
}

POINT_SCHEMA = {  # aids-to-navigation & base stations: one static marker each
    "mmsi": pl.Int64,
    "name": pl.Utf8,
    "kind": pl.Utf8,
    "lat": pl.Float64,
    "lon": pl.Float64,
    "ts": pl.Float64,
}


class BatchWriter:
    """Buffers dict rows and flushes to Parquet parts under a fixed schema."""

    def __init__(self, out_dir: Path, name: str, schema: dict, batch_size: int = 200_000):
        self.dir = out_dir / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.schema = schema
        self.batch_size = batch_size
        self.buffer: list[dict] = []
        self.part_no = 0
        self.total_rows = 0

    def add(self, row: dict):
        self.buffer.append(row)
        if len(self.buffer) >= self.batch_size:
            self.flush()

    def flush(self):
        if not self.buffer:
            return
        df = pl.DataFrame(self.buffer, schema=self.schema)
        path = self.dir / f"part_{self.part_no:05d}.parquet"
        df.write_parquet(path)
        self.total_rows += len(self.buffer)
        self.part_no += 1
        self.buffer = []

    def glob(self) -> str:
        return str(self.dir / "*.parquet")

    def has_data(self) -> bool:
        return self.part_no > 0 or len(self.buffer) > 0


def extract_message(rec: dict) -> tuple[Optional[dict], Optional[dict], Optional[dict]]:
    """
    Classify one decoded AIS record into (track_row, static_row, point_row).
    Any of the three may be None. `rec` is the parsed JSON object for one line.
    """
    msg_type = rec.get("MessageType")
    meta = rec.get("Message", {}) or {}
    md = rec.get("MetaData", {}) or {}
    mmsi = md.get("MMSI")
    lat = md.get("latitude")
    lon = md.get("longitude")
    ts = parse_ts(md.get("time_utc"))
    name = clean_name(md.get("ShipName"))

    if mmsi is None or lat is None or lon is None or ts is None:
        return None, None, None

    inner = meta.get(msg_type, {}) if isinstance(meta, dict) else {}

    if msg_type in ("PositionReport", "StandardClassBPositionReport"):
        track = {
            "mmsi": mmsi,
            "name": name,
            "msg_type": msg_type,
            "ts": ts,
            "lat": lat,
            "lon": lon,
            "sog": inner.get("Sog"),
            "cog": inner.get("Cog"),
            "heading": inner.get("TrueHeading"),
            "nav_status": inner.get("NavigationalStatus"),
        }
        return track, None, None

    if msg_type == "ShipStaticData":
        dim = inner.get("Dimension", {}) or {}
        length = None
        beam = None
        if all(k in dim for k in ("A", "B")):
            length = (dim.get("A") or 0) + (dim.get("B") or 0)
        if all(k in dim for k in ("C", "D")):
            beam = (dim.get("C") or 0) + (dim.get("D") or 0)
        static = {
            "mmsi": mmsi,
            "ts": ts,
            "name": clean_name(inner.get("Name")) or name,
            "callsign": clean_name(inner.get("CallSign")),
            "destination": clean_name(inner.get("Destination")),
            "ship_type_code": inner.get("Type"),
            "length_m": length,
            "beam_m": beam,
            "draught_m": inner.get("MaximumStaticDraught"),
            "imo": inner.get("ImoNumber") or None,
        }
        return None, static, None

    if msg_type == "StaticDataReport":
        report_a = inner.get("ReportA", {}) or {}
        report_b = inner.get("ReportB", {}) or {}
        dim = report_b.get("Dimension", {}) or {}
        length = None
        beam = None
        if report_b.get("Valid") and all(k in dim for k in ("A", "B")):
            length = (dim.get("A") or 0) + (dim.get("B") or 0)
        if report_b.get("Valid") and all(k in dim for k in ("C", "D")):
            beam = (dim.get("C") or 0) + (dim.get("D") or 0)
        static = {
            "mmsi": mmsi,
            "ts": ts,
            "name": clean_name(report_a.get("Name")) or name,
            "callsign": clean_name(report_b.get("CallSign")) if report_b.get("Valid") else None,
            "destination": None,
            "ship_type_code": report_b.get("ShipType") if report_b.get("Valid") else None,
            "length_m": length,
            "beam_m": beam,
            "draught_m": None,
            "imo": None,
        }
        return None, static, None

    if msg_type == "AidsToNavigationReport":
        point = {
            "mmsi": mmsi,
            "name": clean_name(inner.get("Name")) or name or f"AtoN {mmsi}",
            "kind": "aid",
            "lat": lat,
            "lon": lon,
            "ts": ts,
        }
        return None, None, point

    if msg_type == "BaseStationReport":
        point = {
            "mmsi": mmsi,
            "name": name or f"Base Station {mmsi}",
            "kind": "base",
            "lat": lat,
            "lon": lon,
            "ts": ts,
        }
        return None, None, point

    # DataLinkManagementMessage / Interrogation / GnssBroadcastBinaryMessage /
    # UnknownMessage / anything else: no vessel-movement or identity value
    # for a traffic map -- skip.
    return None, None, None


def stream_process(
    input_path: Path,
    out_dir: Path,
    bbox: Optional[tuple[float, float, float, float]],
    start_ts: Optional[float],
    end_ts: Optional[float],
    batch_size: int,
) -> dict:
    tracks = BatchWriter(out_dir, "_tracks_raw", TRACK_SCHEMA, batch_size)
    statics = BatchWriter(out_dir, "_statics_raw", STATIC_SCHEMA, batch_size)
    points = BatchWriter(out_dir, "_points_raw", POINT_SCHEMA, batch_size)

    n_lines = 0
    n_bad_json = 0
    n_skipped_type = 0
    n_out_of_bbox = 0
    n_out_of_time = 0
    n_kept = 0

    def in_bbox(lat, lon):
        if bbox is None:
            return True
        min_lon, min_lat, max_lon, max_lat = bbox
        return (min_lat <= lat <= max_lat) and (min_lon <= lon <= max_lon)

    def in_time(ts):
        if start_ts is not None and ts < start_ts:
            return False
        if end_ts is not None and ts > end_ts:
            return False
        return True

    t0 = time.time()
    logger.info("Opening input file: {}", input_path)
    file_size = input_path.stat().st_size
    logger.info("Input size: {:.2f} GB", file_size / 1e9)

    with open(input_path, "rb") as f:
        for raw_line in f:
            n_lines += 1
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                rec = orjson.loads(raw_line)
            except orjson.JSONDecodeError:
                n_bad_json += 1
                if n_bad_json <= 5:
                    logger.warning("Malformed JSON on line {}", n_lines)
                continue

            track, static, point = extract_message(rec)

            if track is None and static is None and point is None:
                n_skipped_type += 1
            else:
                for row in (track, static, point):
                    if row is None:
                        continue
                    if not in_bbox(row["lat"], row["lon"]) if "lat" in row else False:
                        n_out_of_bbox += 1
                        continue
                    if not in_time(row["ts"]):
                        n_out_of_time += 1
                        continue
                    n_kept += 1
                    if row is track:
                        tracks.add(row)
                    elif row is static:
                        statics.add(row)
                    else:
                        points.add(row)

            if n_lines % 500_000 == 0:
                elapsed = time.time() - t0
                rate = n_lines / elapsed if elapsed > 0 else 0
                logger.info(
                    "  ... {:,} lines read ({:,.0f} lines/sec) | kept {:,} rows",
                    n_lines, rate, n_kept,
                )

    tracks.flush()
    statics.flush()
    points.flush()

    elapsed = time.time() - t0
    logger.success(
        "Streaming pass complete in {:.1f}s -- {:,} lines, {:,} bad JSON, "
        "{:,} skipped (non-movement msg types), {:,} filtered by bbox, "
        "{:,} filtered by time, {:,} rows kept",
        elapsed, n_lines, n_bad_json, n_skipped_type, n_out_of_bbox, n_out_of_time, n_kept,
    )

    return {
        "tracks": tracks,
        "statics": statics,
        "points": points,
        "n_lines": n_lines,
        "n_bad_json": n_bad_json,
    }


def thin_per_group(df: pl.DataFrame, group_col: str, max_points: int) -> pl.DataFrame:
    """Systematically thin rows per group to at most `max_points`, always keeping
    the first and last row of each group so tracks don't lose their endpoints."""
    if max_points is None or max_points <= 0:
        return df
    df = df.with_columns(
        pl.len().over(group_col).alias("_grp_size"),
        pl.int_range(0, pl.len()).over(group_col).alias("_idx"),
    )
    df = df.with_columns(
        ((pl.col("_grp_size") / max_points).ceil().clip(lower_bound=1)).cast(pl.Int64).alias("_step")
    )
    keep = (
        (pl.col("_grp_size") <= max_points)
        | (pl.col("_idx") % pl.col("_step") == 0)
        | (pl.col("_idx") == pl.col("_grp_size") - 1)
    )
    return df.filter(keep).drop(["_grp_size", "_idx", "_step"])


def build_outputs(
    writers: dict,
    max_points_per_ship: int,
    max_total_points: int,
) -> dict:
    tracks_w: BatchWriter = writers["tracks"]
    statics_w: BatchWriter = writers["statics"]
    points_w: BatchWriter = writers["points"]

    if not tracks_w.has_data():
        logger.error("No vessel movement rows survived filtering -- nothing to visualize.")
        tdf = pl.DataFrame(schema=TRACK_SCHEMA)
    else:
        tdf = pl.scan_parquet(tracks_w.glob()).sort(["mmsi", "ts"]).collect()

    logger.info("Raw track points after filtering: {:,}", tdf.height)

    # Thin dense per-ship tracks
    tdf = thin_per_group(tdf, "mmsi", max_points_per_ship)
    logger.info("Track points after per-ship thinning (max {} each): {:,}", max_points_per_ship, tdf.height)

    # Hard global cap: uniform thinning across the whole (already sorted) frame
    if max_total_points and tdf.height > max_total_points:
        step = max(1, tdf.height // max_total_points)
        tdf = tdf.with_row_index("_row")
        tdf = tdf.filter((pl.col("_row") % step == 0)).drop("_row")
        logger.warning(
            "Total points exceeded cap ({:,}); uniformly thinned to {:,}. "
            "Narrow --bbox/--start/--end for full fidelity.",
            max_total_points, tdf.height,
        )

    # ---- static info (name / type / dims), latest non-null wins per mmsi ----
    if statics_w.has_data():
        sdf = pl.scan_parquet(statics_w.glob()).sort(["mmsi", "ts"]).collect()
        static_latest = (
            sdf.group_by("mmsi")
            .agg([
                pl.col("name").drop_nulls().last().alias("static_name"),
                pl.col("callsign").drop_nulls().last().alias("callsign"),
                pl.col("destination").drop_nulls().last().alias("destination"),
                pl.col("ship_type_code").drop_nulls().last().alias("ship_type_code"),
                pl.col("length_m").drop_nulls().last().alias("length_m"),
                pl.col("beam_m").drop_nulls().last().alias("beam_m"),
                pl.col("draught_m").drop_nulls().last().alias("draught_m"),
                pl.col("imo").drop_nulls().last().alias("imo"),
            ])
        )
    else:
        static_latest = pl.DataFrame(schema={
            "mmsi": pl.Int64, "static_name": pl.Utf8, "callsign": pl.Utf8,
            "destination": pl.Utf8, "ship_type_code": pl.Int64, "length_m": pl.Int64,
            "beam_m": pl.Int64, "draught_m": pl.Float64, "imo": pl.Int64,
        })

    # best-effort name per mmsi from the track stream itself (fallback source)
    track_name = (
        tdf.filter(pl.col("name").is_not_null())
        .group_by("mmsi")
        .agg(pl.col("name").last().alias("track_name"))
    )

    ships_meta = (
        tdf.select("mmsi").unique()
        .join(static_latest, on="mmsi", how="left")
        .join(track_name, on="mmsi", how="left")
        .with_columns(
            pl.coalesce(["static_name", "track_name"]).fill_null("Unknown Vessel").alias("name")
        )
    )

    # ---- assemble per-ship JSON structure ----
    logger.info("Assembling per-ship track structures for {:,} vessels ...", ships_meta.height)
    meta_rows = {r["mmsi"]: r for r in ships_meta.to_dicts()}

    ships_out: dict[str, Any] = {}
    for mmsi, group in tdf.group_by("mmsi", maintain_order=True):
        mmsi_val = mmsi[0] if isinstance(mmsi, tuple) else mmsi
        m = meta_rows.get(mmsi_val, {})
        pts = []
        for row in group.iter_rows(named=True):
            pts.append([
                round(row["ts"], 1),
                round(row["lat"], 5),
                round(row["lon"], 5),
                row["sog"],
                row["cog"],
                row["heading"],
                row["nav_status"],
            ])
        type_code = m.get("ship_type_code")
        ships_out[str(mmsi_val)] = {
            "mmsi": mmsi_val,
            "name": m.get("name") or "Unknown Vessel",
            "callsign": m.get("callsign"),
            "destination": m.get("destination"),
            "type_code": type_code,
            "category": ship_type_category(type_code),
            "length_m": m.get("length_m"),
            "beam_m": m.get("beam_m"),
            "draught_m": m.get("draught_m"),
            "imo": m.get("imo"),
            "points": pts,
        }

    # ---- static points: aids to navigation & base stations (dedupe, keep latest) ----
    aids_out = []
    bases_out = []
    if points_w.has_data():
        pdf = pl.scan_parquet(points_w.glob()).sort(["mmsi", "ts"]).collect()
        latest_points = (
            pdf.group_by(["mmsi", "kind"])
            .agg([
                pl.col("name").drop_nulls().last().alias("name"),
                pl.col("lat").last().alias("lat"),
                pl.col("lon").last().alias("lon"),
                pl.col("ts").last().alias("ts"),
            ])
        )
        for row in latest_points.iter_rows(named=True):
            entry = {
                "id": row["mmsi"],
                "name": row["name"],
                "lat": round(row["lat"], 5),
                "lon": round(row["lon"], 5),
            }
            if row["kind"] == "aid":
                aids_out.append(entry)
            else:
                bases_out.append(entry)

    if tdf.height:
        bbox_out = {
            "min_lat": tdf["lat"].min(), "max_lat": tdf["lat"].max(),
            "min_lon": tdf["lon"].min(), "max_lon": tdf["lon"].max(),
        }
        time_out = {"min_ts": tdf["ts"].min(), "max_ts": tdf["ts"].max()}
    else:
        bbox_out = {"min_lat": -90, "max_lat": 90, "min_lon": -180, "max_lon": 180}
        time_out = {"min_ts": 0, "max_ts": 0}

    return {
        "ships": ships_out,
        "aids": aids_out,
        "bases": bases_out,
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "ship_count": len(ships_out),
            "point_count": int(tdf.height),
            "aid_count": len(aids_out),
            "base_count": len(bases_out),
            "bbox": bbox_out,
            "time_range": time_out,
        },
    }


def run_pipeline(
    input_path: Path,
    bbox: Optional[tuple[float, float, float, float]] = None,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
    batch_size: int = 200_000,
    max_points_per_ship: int = 2000,
    max_total_points: int = 300_000,
) -> dict:
    """Run the full pipeline end to end and return the in-memory result dict
    (`{"ships": ..., "aids": ..., "bases": ..., "meta": ...}`) that the NiceGUI
    app renders directly -- no intermediate files are left behind. A temporary
    directory is used to stage Parquet parts during streaming ingestion so
    memory stays bounded even on huge inputs; it's cleaned up automatically.
    """
    with tempfile.TemporaryDirectory(prefix="ais_scope_") as tmp:
        tmp_dir = Path(tmp)
        writers = stream_process(input_path, tmp_dir, bbox, start_ts, end_ts, batch_size)
        result = build_outputs(writers, max_points_per_ship, max_total_points)

    logger.info(
        "Summary: {} ships, {} track points, {} aids-to-nav, {} base stations",
        result["meta"]["ship_count"], result["meta"]["point_count"],
        result["meta"]["aid_count"], result["meta"]["base_count"],
    )
    return result
