from __future__ import annotations

import csv
import logging
import sqlite3
from pathlib import Path
from urllib.parse import quote

from app.providers.scale.base import BodyMetricEntry

logger = logging.getLogger(__name__)

CSV_HEADER = [
    "date",
    "source",
    "weight_kg",
    "body_fat_pct",
    "muscle_kg",
    "visceral_fat",
    "bmr_kcal",
]


def _opt_float(val: str | float | int | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fmt_float(val: float | None) -> str:
    if val is None:
        return ""
    return f"{val:.2f}".rstrip("0").rstrip(".")


class ZeppAndManualScaleProvider:
    def __init__(self, csv_path: Path, zepp_db_path: Path | None = None) -> None:
        self.csv_path = csv_path
        self.zepp_db_path = zepp_db_path

    def _ensure_csv(self) -> None:
        if not self.csv_path.exists():
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            with self.csv_path.open("w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerow(CSV_HEADER)

    def _read_all(self) -> list[BodyMetricEntry]:
        if not self.csv_path.exists():
            return []
        entries: list[BodyMetricEntry] = []
        with self.csv_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if not row or not row.get("date"):
                    continue
                entries.append(
                    BodyMetricEntry(
                        date=row["date"].strip(),
                        source=(row.get("source") or "manual").strip(),
                        weight_kg=_opt_float(row.get("weight_kg")),
                        body_fat_pct=_opt_float(row.get("body_fat_pct")),
                        muscle_kg=_opt_float(row.get("muscle_kg")),
                        visceral_fat=_opt_float(row.get("visceral_fat")),
                        bmr_kcal=_opt_float(row.get("bmr_kcal")),
                    )
                )
        return entries

    @staticmethod
    def _dedup_key(e: BodyMetricEntry) -> tuple[str, str, str, str]:
        return (e.date, e.source, _fmt_float(e.weight_kg), _fmt_float(e.body_fat_pct))

    def record_entry(self, entry: BodyMetricEntry) -> bool:
        self._ensure_csv()
        existing = {self._dedup_key(e) for e in self._read_all()}
        if self._dedup_key(entry) in existing:
            return False
        with self.csv_path.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(
                [
                    entry.date,
                    entry.source,
                    _fmt_float(entry.weight_kg),
                    _fmt_float(entry.body_fat_pct),
                    _fmt_float(entry.muscle_kg),
                    _fmt_float(entry.visceral_fat),
                    _fmt_float(entry.bmr_kcal),
                ]
            )
        return True

    def get_recent_entries(self, limit: int = 10) -> list[BodyMetricEntry]:
        if limit <= 0:
            return []
        entries = self._read_all()
        entries.sort(key=lambda e: e.date)
        return entries[-limit:]

    def sync_latest(self) -> list[BodyMetricEntry]:
        if self.zepp_db_path is None or not self.zepp_db_path.is_file():
            return []
        added: list[BodyMetricEntry] = []
        encoded = quote(str(self.zepp_db_path.resolve()), safe="/:")
        conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON")
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            candidate_table = next(
                (
                    name
                    for name in (
                        "body_composition",
                        "body_metrics",
                        "body_metric",
                        "weight_records",
                        "weigh_ins",
                    )
                    if name in tables
                ),
                None,
            )
            if candidate_table is None:
                logger.info("No body composition table found in %s", self.zepp_db_path)
                return []
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({candidate_table})").fetchall()}
            date_col = "date" if "date" in cols else ("day" if "day" in cols else None)
            weight_col = (
                "weight_kg" if "weight_kg" in cols else ("weight" if "weight" in cols else None)
            )
            if not date_col or not weight_col:
                logger.warning("Body table %s missing date/weight cols: %s", candidate_table, cols)
                return []
            rows = conn.execute(
                f"SELECT * FROM {candidate_table} ORDER BY {date_col} DESC LIMIT 14"
            ).fetchall()
            for r in reversed(rows):
                keys = r.keys()
                entry = BodyMetricEntry(
                    date=str(r[date_col])[:10],
                    source="zepp",
                    weight_kg=_opt_float(r[weight_col]),
                    body_fat_pct=_opt_float(
                        r["body_fat_pct"]
                        if "body_fat_pct" in keys
                        else (r["body_fat"] if "body_fat" in keys else None)
                    ),
                    muscle_kg=_opt_float(
                        r["muscle_kg"]
                        if "muscle_kg" in keys
                        else (r["muscle"] if "muscle" in keys else None)
                    ),
                    visceral_fat=_opt_float(r["visceral_fat"] if "visceral_fat" in keys else None),
                    bmr_kcal=_opt_float(
                        r["bmr_kcal"]
                        if "bmr_kcal" in keys
                        else (r["bmr"] if "bmr" in keys else None)
                    ),
                )
                if entry.weight_kg is not None and self.record_entry(entry):
                    added.append(entry)
        finally:
            conn.close()
        return added
