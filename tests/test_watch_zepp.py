from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.providers.watch.base import SyncStatus
from app.providers.watch.zepp import ZeppWatchProvider


def _make_fake_cli(tmp_path: Path, script_body: str) -> Path:
    cli = tmp_path / "fake_zepp_cli.py"
    cli.write_text("#!/usr/bin/env python3\n" + script_body, encoding="utf-8")
    cli.chmod(0o755)
    return cli


@pytest.mark.asyncio
async def test_sync_exit_code_8_loops_and_succeeds(tmp_path: Path):
    counter_file = tmp_path / "detail_calls.txt"
    cli = _make_fake_cli(
        tmp_path,
        f"""
import sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == "sync":
    print('{{"synced": 1, "new_runs": 1}}')
    sys.exit(0)
if args[0] == "workout-details":
    p = Path({str(counter_file)!r})
    n = int(p.read_text()) + 1 if p.exists() else 1
    p.write_text(str(n))
    sys.exit(8 if n < 2 else 0)
""",
    )
    provider = ZeppWatchProvider(tmp_path, cli_bin=str(cli), max_detail_loops=3)
    res = await provider.sync_incremental()
    assert res.status == SyncStatus.OK
    assert int(counter_file.read_text()) >= 2


@pytest.mark.asyncio
async def test_sync_exit_code_4_locked_and_3_auth_expired(tmp_path: Path):
    cli_locked = _make_fake_cli(tmp_path, "import sys; sys.exit(4)\n")
    p_locked = ZeppWatchProvider(tmp_path, cli_bin=str(cli_locked))
    assert (await p_locked.sync_incremental()).status == SyncStatus.LOCKED

    cli_auth = _make_fake_cli(tmp_path, "import sys; sys.exit(3)\n")
    p_auth = ZeppWatchProvider(tmp_path, cli_bin=str(cli_auth))
    assert (await p_auth.sync_incremental()).status == SyncStatus.AUTH_EXPIRED


def test_read_zepp_db_ignores_short_naps_and_returns_workouts(tmp_path: Path):
    db = tmp_path / "zepp.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE sleep_records (
            date TEXT, duration_min INTEGER, is_nap INTEGER, sleep_hrv REAL, rhr REAL
        );
        CREATE TABLE daily_readiness (date TEXT, score REAL);
        CREATE TABLE workouts (
            id TEXT, sport TEXT, start_ts INTEGER, end_ts INTEGER, duration_min INTEGER, title TEXT
        );
        CREATE TABLE training_plans (
            date TEXT, sport TEXT, name TEXT, local_only INTEGER
        );
        INSERT INTO sleep_records VALUES ('2026-12-28', 25, 1, NULL, NULL);
        INSERT INTO sleep_records VALUES ('2026-12-28', 450, 0, 58.0, 52.0);
        INSERT INTO daily_readiness VALUES ('2026-12-28', 81.0);
        INSERT INTO workouts VALUES ('w1', 'strength', 1798386000, 1798388400, 40, '力量训练');
        INSERT INTO training_plans VALUES ('2026-12-28', 'running', 'Z2 轻松跑 35m', 0);
        INSERT INTO training_plans VALUES ('2026-12-28', 'strength', '上肢力量', 1);
        """
    )
    conn.commit()
    conn.close()

    provider = ZeppWatchProvider(tmp_path)
    sleep = provider.get_today_sleep("2026-12-28")
    assert sleep is not None
    assert sleep.duration_min == 450
    assert sleep.hrv == 58.0
    assert sleep.readiness == 81.0

    workouts = provider.get_workouts_after(1798380000)
    assert len(workouts) == 1 and workouts[0].workout_id == "w1"

    plans = provider.get_active_plan(days=7, from_date="2026-12-28")
    assert len(plans) == 2
    assert any(p.sport == "running" and p.watch_synced for p in plans)
    assert any(p.sport == "strength" and not p.watch_synced for p in plans)
