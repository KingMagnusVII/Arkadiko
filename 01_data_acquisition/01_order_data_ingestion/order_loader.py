"""Load source transactions as canonical order records."""

import csv
import json
from collections.abc import Iterator, Mapping
from pathlib import Path

REQUIRED_FIELDS = ("order_id", "product_id", "quantity", "order_date")


def load_orders(source_config: Mapping) -> Iterator[dict]:
    """Yield mapped records from one CSV, JSON array, or JSONL source.

    Paths are resolved relative to the caller's working directory.
    Values retain their source types (CSV values are strings).
    """
    path = Path(source_config["path"])
    fmt = source_config["format"]
    field_map = dict(source_config["field_map"])
    if fmt not in {"csv", "json", "jsonl"}:
        raise ValueError(f"Unsupported order format: {fmt!r}")
    missing = [field for field in REQUIRED_FIELDS if field not in field_map]
    if missing:
        raise ValueError(f"Missing required field mappings: {', '.join(missing)}")

    with path.open(encoding="utf-8-sig", newline="") as handle:
        if fmt == "csv":
            rows = csv.DictReader(handle)
            if rows.fieldnames is None:
                raise ValueError(f"{path}: missing CSV header")
            absent = set(field_map.values()) - set(rows.fieldnames)
            if absent:
                raise ValueError(f"{path}: missing source fields: {sorted(absent)}")
        elif fmt == "json":
            rows = json.load(handle)
            if not isinstance(rows, list):
                raise ValueError(f"{path}: expected a JSON array of records")
        else:
            rows = (json.loads(line) for line in handle if line.strip())

        for index, row in enumerate(rows, 1):
            if not isinstance(row, Mapping):
                raise ValueError(f"{path}: record {index} is not an object")
            absent = [name for name in field_map.values() if name not in row]
            if absent:
                raise ValueError(f"{path}: record {index} missing source fields: {absent}")
            yield {canonical: row[source] for canonical, source in field_map.items()}
