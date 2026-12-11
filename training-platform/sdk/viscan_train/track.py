"""Helpers for code running inside a job. They work offline and need no token."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any


def data_dir() -> Path:
    """The dataset chosen for this job (read-only). Locally: ./data."""
    return Path(os.environ.get("VISCAN_DATA_DIR", "data"))


def output_dir() -> Path:
    """Write models, plots and results here; you can download them after the run."""
    path = Path(os.environ.get("VISCAN_OUTPUT_DIR", "outputs"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def job_id() -> str | None:
    return os.environ.get("VISCAN_JOB_ID")


def _clean(value: Any) -> Any:
    if hasattr(value, "item"):  # torch / numpy scalars
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def log(step: int | None = None, **values: Any) -> None:
    """Record numbers for the dashboard's charts, e.g. log(step=5, loss=0.3, lr=1e-4)."""
    row: dict[str, Any] = {"time": round(time.time(), 3)}
    if step is not None:
        row["step"] = int(step)
    row.update({k: _clean(v) for k, v in values.items()})
    with open(output_dir() / "metrics.jsonl", "a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")
