"""
Command-line entry point for ais_scope.

Registered as the `ais-scope` console script (see pyproject.toml). Argument
parsing is handled by `tyro`, generated directly from the `Args` dataclass
below -- each field's inline docstring becomes its `--help` text.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

import tyro
from loguru import logger

from ais_scope.app import run_app
from ais_scope.pipeline import run_pipeline


@dataclass
class Args:
    """Process a giant AIS JSONL file and serve it as a live, scrubbable map."""

    input: Path
    """Path to the input .jsonl file."""

    bbox: Optional[Tuple[float, float, float, float]] = None
    """Region-of-interest filter applied during ingestion: min_lon min_lat max_lon max_lat."""

    start: Optional[str] = None
    """ISO8601 start time filter, e.g. 2026-07-03T00:00:00."""

    end: Optional[str] = None
    """ISO8601 end time filter."""

    max_points_per_ship: int = 2_000_000_000_000
    """Thin cap on track points kept per vessel."""

    max_total_points: int = 300_000_000_000_000_000
    """Hard cap on total track points across all vessels."""

    batch_size: int = 200_000
    """Lines buffered per Parquet part during streaming ingestion."""

    host: str = "127.0.0.1"
    """Host to serve the map on."""

    port: int = 8080
    """Port to serve the map on."""


def _parse_time_arg(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def main() -> None:
    args = tyro.cli(Args)

    logger.remove()
    logger.add(sys.stderr, format="<green>{time:HH:mm:ss}</green> | <level>{level:<8}</level> | {message}", level="INFO")

    start_ts = _parse_time_arg(args.start)
    end_ts = _parse_time_arg(args.end)

    if args.bbox:
        logger.info("Region of interest filter (ingestion-time): {}", args.bbox)
    if start_ts or end_ts:
        logger.info("Time filter (ingestion-time): {} -> {}", args.start, args.end)

    data = run_pipeline(
        input_path=args.input,
        bbox=args.bbox,
        start_ts=start_ts,
        end_ts=end_ts,
        batch_size=args.batch_size,
        max_points_per_ship=args.max_points_per_ship,
        max_total_points=args.max_total_points,
    )

    logger.success("Serving on http://{}:{}", args.host, args.port)
    run_app(data, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
