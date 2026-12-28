from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.providers.watch.base import (
    SleepSnapshot,
    SyncResult,
    SyncStatus,
    WatchPlanEntry,
    WorkoutRecord,
)

logger = logging.getLogger(__name__)


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _is_truthy_flag(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val).strip().lower() in ("1", "true", "yes", "y", "nap")


def _to_epoch(val: Any, tz_name: str = "Asia/Shanghai") -> int:
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)):
        iv = int(val)
        return iv // 1000 if iv > 10_000_000_000 else iv
    text = str(val).strip()
    try:
        fv = float(text)
        iv = int(fv)
        return iv // 1000 if iv > 10_000_000_000 else iv
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        return int(dt.timestamp())
    except ValueError:
        return 0


class ZeppWatchProvider:
    def __init__(
        self,
        data_dir: Path,
        cli_bin: str = "zeppbridge-cli",
        mcp_bin: str = "zeppbridge-mcp",
        max_detail_loops: int = 3,
        cmd_timeout_sec: float = 120.0,
        tz_name: str = "Asia/Shanghai",
    ) -> None:
        self.data_dir = data_dir
        self.cli_bin = cli_bin
        self.mcp_bin = mcp_bin
        self.max_detail_loops = max_detail_loops
        self.cmd_timeout_sec = cmd_timeout_sec
        self.tz_name = tz_name

    @property
    def db_path(self) -> Path:
        return self.data_dir / "zepp.db"

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["ZEPPBRIDGE_CREDENTIAL_STORE"] = "file"
        env["ZEPPBRIDGE_DATA_DIR"] = str(self.data_dir)
        return env

    async def _run_cli(self, *args: str) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.cli_bin,
                *args,
                env=self._build_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return 127, "", f"{self.cli_bin} binary not found"
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=self.cmd_timeout_sec)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", "zeppbridge-cli timed out"
        return (
            proc.returncode or 0,
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )

    async def _drain_details_channel(self, channel: str) -> tuple[SyncStatus, str, bool]:
        remaining = False
        for _ in range(self.max_detail_loops):
            d_code, _, d_err = await self._run_cli(
                "workout-details", "--channel", channel, "--max-items", "20", "--json"
            )
            if d_code == 4:
                return SyncStatus.LOCKED, f"write lock busy during {channel} workout-details", True
            if d_code == 3:
                return SyncStatus.AUTH_EXPIRED, d_err.strip() or f"{channel} auth expired", True
            if d_code == 0:
                return SyncStatus.OK, "", False
            if d_code == 8:
                remaining = True
                continue
            return (
                SyncStatus.ERROR,
                d_err.strip() or f"{channel} workout-details failed (exit {d_code})",
                True,
            )
        return SyncStatus.OK, "", remaining

    async def sync_incremental(self) -> SyncResult:
        code, _, stderr = await self._run_cli("sync", "--mode", "incremental", "--json")
        if code == 4:
            return SyncResult(SyncStatus.LOCKED, "zeppbridge write lock busy (exit 4)")
        if code == 3:
            return SyncResult(SyncStatus.AUTH_EXPIRED, stderr.strip() or "auth expired (exit 3)")
        if code != 0:
            return SyncResult(SyncStatus.ERROR, stderr.strip() or f"sync failed (exit {code})")

        details_remaining = False
        for channel in ("advanced", "official"):
            st, detail, rem = await self._drain_details_channel(channel)
            if st != SyncStatus.OK:
                return SyncResult(st, detail, details_remaining=rem)
            details_remaining = details_remaining or rem

        return SyncResult(SyncStatus.OK, "synced", details_remaining=details_remaining)

    def _open_ro(self) -> sqlite3.Connection | None:
        if not self.db_path.is_file():
            return None
        encoded = quote(str(self.db_path.resolve()), safe="/:")
        conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    @staticmethod
    def _tables(conn: sqlite3.Connection) -> set[str]:
        return {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

    @staticmethod
    def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def get_today_sleep(self, today_str: str) -> SleepSnapshot | None:
        conn = self._open_ro()
        if conn is None:
            return None
        try:
            tables = self._tables(conn)
            sleep_tbl = next(
                (
                    t
                    for t in ("sleep_records", "sleep_sessions", "sleep_session", "sleep")
                    if t in tables
                ),
                None,
            )
            if sleep_tbl is None:
                logger.warning("No recognized sleep table in %s (tables=%s)", self.db_path, tables)
                return None
            cols = self._cols(conn, sleep_tbl)
            date_col = next((c for c in ("date", "day", "sleep_date") if c in cols), None)
            dur_col = next(
                (
                    c
                    for c in (
                        "duration_min",
                        "total_minutes",
                        "duration_minutes",
                        "duration_sec",
                        "duration_seconds",
                    )
                    if c in cols
                ),
                None,
            )
            if not date_col or not dur_col:
                logger.warning(
                    "Sleep table %s missing expected date/duration cols: %s", sleep_tbl, cols
                )
                return None
            dur_div = 60 if "sec" in dur_col else 1

            rows = conn.execute(
                f"SELECT * FROM {sleep_tbl} WHERE substr({date_col}, 1, 10) = ?", (today_str,)
            ).fetchall()
            main_rows = []
            for r in rows:
                keys = r.keys()
                is_nap = _is_truthy_flag(r["is_nap"]) if "is_nap" in keys else False
                if not is_nap and "sleep_type" in keys:
                    is_nap = str(r["sleep_type"] or "").lower() == "nap"
                if not is_nap and "type" in keys:
                    is_nap = str(r["type"] or "").lower() == "nap"
                dur_min = int((r[dur_col] or 0) // dur_div)
                if not is_nap and dur_min >= 90:
                    main_rows.append((dur_min, r))
            if not main_rows:
                return None

            best_dur, best = max(main_rows, key=lambda pair: pair[0])
            bkeys = best.keys()
            hrv = _opt_float(
                best["sleep_hrv"]
                if "sleep_hrv" in bkeys
                else (best["hrv"] if "hrv" in bkeys else None)
            )
            rhr = _opt_float(
                best["rhr"]
                if "rhr" in bkeys
                else (best["resting_hr"] if "resting_hr" in bkeys else None)
            )
            readiness = _opt_float(best["readiness"] if "readiness" in bkeys else None)

            if readiness is None or hrv is None:
                r_tbl = next(
                    (
                        t
                        for t in ("daily_readiness", "readiness", "daily_metrics", "daily_metric")
                        if t in tables
                    ),
                    None,
                )
                if r_tbl is not None:
                    r_cols = self._cols(conn, r_tbl)
                    rd_col = next((c for c in ("date", "day") if c in r_cols), None)
                    sc_col = next(
                        (c for c in ("score", "readiness", "readiness_score") if c in r_cols),
                        None,
                    )
                    if rd_col:
                        rr = conn.execute(
                            f"SELECT * FROM {r_tbl} WHERE substr({rd_col}, 1, 10) = ? LIMIT 1",
                            (today_str,),
                        ).fetchone()
                        if rr is not None:
                            if readiness is None and sc_col:
                                readiness = _opt_float(rr[sc_col])
                            if hrv is None:
                                for hcol in ("sleep_hrv", "hrv"):
                                    if hcol in rr.keys() and rr[hcol] is not None:
                                        hrv = _opt_float(rr[hcol])
                                        break
            return SleepSnapshot(
                date=today_str,
                duration_min=best_dur,
                hrv=hrv,
                readiness=readiness,
                rhr=rhr,
            )
        finally:
            conn.close()

    def get_workouts_after(self, since_end_ts: int) -> list[WorkoutRecord]:
        conn = self._open_ro()
        if conn is None:
            return []
        try:
            tables = self._tables(conn)
            w_tbl = next(
                (
                    t
                    for t in ("workouts", "workout_sessions", "workout", "activities")
                    if t in tables
                ),
                None,
            )
            if w_tbl is None:
                logger.warning(
                    "No recognized workout table in %s (tables=%s)", self.db_path, tables
                )
                return []
            cols = self._cols(conn, w_tbl)
            id_col = next((c for c in ("id", "workout_id", "track_id") if c in cols), None)
            sport_col = next((c for c in ("sport", "sport_type", "type") if c in cols), None)
            start_col = next(
                (c for c in ("start_ts", "start_time", "started_at") if c in cols), None
            )
            end_col = next((c for c in ("end_ts", "end_time", "ended_at") if c in cols), None)
            if not id_col or not start_col:
                logger.warning("Workout table %s missing id/start columns: %s", w_tbl, cols)
                return []

            rows = conn.execute(f"SELECT * FROM {w_tbl}").fetchall()
            out: list[WorkoutRecord] = []
            for r in rows:
                keys = r.keys()
                start_ts = _to_epoch(r[start_col], self.tz_name)
                if end_col and r[end_col] is not None:
                    end_ts = _to_epoch(r[end_col], self.tz_name)
                else:
                    dur_s = 0
                    if "duration_sec" in keys and r["duration_sec"] is not None:
                        dur_s = int(r["duration_sec"])
                    elif "duration_min" in keys and r["duration_min"] is not None:
                        dur_s = int(r["duration_min"]) * 60
                    end_ts = start_ts + dur_s

                if end_ts <= since_end_ts:
                    continue
                dur_min = int(
                    r["duration_min"]
                    if "duration_min" in keys and r["duration_min"] is not None
                    else max(1, (end_ts - start_ts) // 60)
                )
                title = str(r["title"] if "title" in keys and r["title"] else "")
                out.append(
                    WorkoutRecord(
                        workout_id=str(r[id_col]),
                        sport=str(r[sport_col] if sport_col else "unknown"),
                        start_ts=start_ts,
                        end_ts=end_ts,
                        duration_min=dur_min,
                        title=title,
                    )
                )
            out.sort(key=lambda w: (w.start_ts, w.end_ts))
            return out
        finally:
            conn.close()

    def get_active_plan(self, days: int = 7, from_date: str | None = None) -> list[WatchPlanEntry]:
        conn = self._open_ro()
        if conn is None:
            return []
        try:
            tables = self._tables(conn)
            p_tbl = next(
                (
                    t
                    for t in (
                        "training_plans",
                        "training_plan_items",
                        "training_plan",
                        "planned_workouts",
                    )
                    if t in tables
                ),
                None,
            )
            if p_tbl is None:
                return []
            cols = self._cols(conn, p_tbl)
            date_col = next((c for c in ("date", "plan_date", "scheduled_date") if c in cols), None)
            name_col = next((c for c in ("name", "title") if c in cols), None)
            if not date_col or not name_col:
                return []

            start_day = (
                datetime.strptime(from_date, "%Y-%m-%d").date()
                if from_date
                else datetime.now(ZoneInfo(self.tz_name)).date()
            )
            end_day_exclusive = start_day + timedelta(days=days)
            rows = conn.execute(
                f"SELECT * FROM {p_tbl} WHERE substr({date_col}, 1, 10) >= ? "
                f"AND substr({date_col}, 1, 10) < ? ORDER BY {date_col} ASC",
                (start_day.isoformat(), end_day_exclusive.isoformat()),
            ).fetchall()
            out: list[WatchPlanEntry] = []
            watch_sports = (
                "running",
                "cycling",
                "swimming",
                "pool_swimming",
                "open_water_swimming",
            )
            for r in rows:
                keys = r.keys()
                if "status" in keys and str(r["status"] or "").lower() in (
                    "draft",
                    "archived",
                    "superseded",
                    "deleted",
                ):
                    continue
                sport = str(r["sport"] if "sport" in keys and r["sport"] else "unknown")
                if "local_only" in keys and r["local_only"] is not None:
                    local_only = _is_truthy_flag(r["local_only"])
                else:
                    local_only = sport.lower() not in watch_sports
                out.append(
                    WatchPlanEntry(
                        date=str(r[date_col])[:10],
                        sport=sport,
                        name=str(r[name_col]),
                        watch_synced=not local_only,
                    )
                )
            return out
        finally:
            conn.close()

    async def publish_training_plan(self) -> dict[str, Any]:
        params = StdioServerParameters(
            command=self.mcp_bin,
            args=[],
            env=self._build_env(),
        )
        text_parts: list[str] = []
        is_error = False
        try:
            async with asyncio.timeout(self.cmd_timeout_sec):
                async with stdio_client(params) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        result = await session.call_tool("publish_training_plan", arguments={})
                        text_parts = [
                            getattr(c, "text", str(c)) for c in getattr(result, "content", [])
                        ]
                        is_error = bool(
                            getattr(result, "is_error", False) or getattr(result, "isError", False)
                        )
        except BaseExceptionGroup as eg:
            leaves: list[Exception] = []
            stack: list[BaseException] = list(eg.exceptions)
            while stack:
                cur = stack.pop()
                if isinstance(cur, BaseExceptionGroup):
                    stack.extend(cur.exceptions)
                elif isinstance(cur, Exception):
                    leaves.append(cur)
                else:
                    raise
            if len(leaves) == 1:
                raise leaves[0] from None
            raise RuntimeError("; ".join(str(e) for e in leaves) or str(eg)) from None

        if is_error:
            err_text = " ".join(text_parts) or "publish_training_plan returned error"
            raise RuntimeError(err_text)
        return {"ok": True, "output": "\n".join(text_parts)}
