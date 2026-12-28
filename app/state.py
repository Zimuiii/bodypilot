from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ProposalStatus = Literal[
    "pending", "publishing", "approved", "dismissed", "superseded", "partial_failed"
]


@dataclass
class SessionState:
    user_id: str
    session_id: str
    turn_count: int
    rotated_at: int
    backend: str = "default"
    has_images: bool = False


@dataclass
class ProposalRecord:
    id: str
    user_id: str
    summary: str
    payload_json: str
    status: ProposalStatus
    card_out_track_id: str | None
    created_at: int
    updated_at: int
    error: str | None = None
    superseded_track_ids: tuple[str, ...] = ()


@dataclass
class WatcherWatermark:
    user_id: str
    last_reviewed_workout_end_ts: int = 0
    last_morning_report_date: str = ""
    morning_sleep_first_seen_ts: int = 0
    morning_sleep_date: str = ""
    last_report_path: str = ""


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _tx(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    user_id TEXT NOT NULL,
                    backend TEXT NOT NULL DEFAULT 'agy',
                    session_id TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    rotated_at INTEGER NOT NULL,
                    has_images INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, backend)
                );

                CREATE TABLE IF NOT EXISTS proposals (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    card_out_track_id TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_proposals_user_status
                    ON proposals (user_id, status, created_at);

                CREATE TABLE IF NOT EXISTS watcher_state (
                    user_id TEXT PRIMARY KEY,
                    last_reviewed_workout_end_ts INTEGER NOT NULL DEFAULT 0,
                    last_morning_report_date TEXT NOT NULL DEFAULT '',
                    morning_sleep_first_seen_ts INTEGER NOT NULL DEFAULT 0,
                    morning_sleep_date TEXT NOT NULL DEFAULT '',
                    last_report_path TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS alert_throttle (
                    user_id TEXT NOT NULL,
                    alert_key TEXT NOT NULL,
                    last_sent_ts INTEGER NOT NULL,
                    PRIMARY KEY (user_id, alert_key)
                );
                """
            )
            cols = {
                str(row["name"]) for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "backend" not in cols:
                conn.executescript(
                    """
                    CREATE TABLE sessions_v2 (
                        user_id TEXT NOT NULL,
                        backend TEXT NOT NULL DEFAULT 'agy',
                        session_id TEXT NOT NULL,
                        turn_count INTEGER NOT NULL DEFAULT 0,
                        rotated_at INTEGER NOT NULL,
                        has_images INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (user_id, backend)
                    );
                    INSERT INTO sessions_v2 (
                        user_id, backend, session_id, turn_count, rotated_at, has_images
                    )
                    SELECT user_id, 'agy', session_id, turn_count, rotated_at, 0
                    FROM sessions;
                    DROP TABLE sessions;
                    ALTER TABLE sessions_v2 RENAME TO sessions;
                    """
                )
            elif "has_images" not in cols:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN has_images INTEGER NOT NULL DEFAULT 0"
                )

    def recover_stuck_publishing(self) -> int:
        now = int(time.time())
        with self._tx(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE proposals SET status = 'partial_failed', updated_at = ?, "
                "error = 'Interrupted during publish before restart' "
                "WHERE status = 'publishing'",
                (now,),
            )
            return cur.rowcount

    def get_session(self, user_id: str, backend: str = "default") -> SessionState | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT user_id, backend, session_id, turn_count, rotated_at, has_images "
                "FROM sessions WHERE user_id = ? AND backend = ?",
                (user_id, backend),
            ).fetchone()
            if row is None:
                return None
            return SessionState(
                user_id=row["user_id"],
                session_id=row["session_id"],
                turn_count=row["turn_count"],
                rotated_at=row["rotated_at"],
                backend=row["backend"],
                has_images=bool(row["has_images"]),
            )

    def upsert_session(
        self,
        user_id: str,
        session_id: str,
        turn_count: int,
        rotated_at: int,
        backend: str = "default",
        has_images: bool = False,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    user_id, backend, session_id, turn_count, rotated_at, has_images
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, backend) DO UPDATE SET
                    session_id = excluded.session_id,
                    turn_count = excluded.turn_count,
                    rotated_at = excluded.rotated_at,
                    has_images = excluded.has_images
                """,
                (user_id, backend, session_id, turn_count, rotated_at, int(bool(has_images))),
            )

    def delete_session(self, user_id: str, backend: str = "default") -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND backend = ?",
                (user_id, backend),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_proposal(
        row: sqlite3.Row, superseded_tracks: tuple[str, ...] = ()
    ) -> ProposalRecord:
        return ProposalRecord(
            id=row["id"],
            user_id=row["user_id"],
            summary=row["summary"],
            payload_json=row["payload_json"],
            status=row["status"],
            card_out_track_id=row["card_out_track_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            error=row["error"],
            superseded_track_ids=superseded_tracks,
        )

    def create_proposal(
        self,
        user_id: str,
        summary: str,
        payload_json: str,
        card_out_track_id: str | None = None,
    ) -> ProposalRecord:
        now = int(time.time())
        prop_id = uuid.uuid4().hex[:12]
        with self._tx(immediate=True) as conn:
            old_rows = conn.execute(
                "SELECT card_out_track_id FROM proposals "
                "WHERE user_id = ? AND status = 'pending' AND card_out_track_id IS NOT NULL",
                (user_id,),
            ).fetchall()
            old_tracks = tuple(
                str(r["card_out_track_id"]) for r in old_rows if r["card_out_track_id"]
            )
            conn.execute(
                "UPDATE proposals SET status = 'superseded', updated_at = ? "
                "WHERE user_id = ? AND status = 'pending'",
                (now, user_id),
            )
            conn.execute(
                """
                INSERT INTO proposals (
                    id, user_id, summary, payload_json, status,
                    card_out_track_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (prop_id, user_id, summary, payload_json, card_out_track_id, now, now),
            )
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (prop_id,)).fetchone()
            return self._row_to_proposal(row, superseded_tracks=old_tracks)

    def set_proposal_card_track_id(self, proposal_id: str, out_track_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE proposals SET card_out_track_id = ?, updated_at = ? WHERE id = ?",
                (out_track_id, int(time.time()), proposal_id),
            )

    def get_proposal(self, proposal_id: str) -> ProposalRecord | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return self._row_to_proposal(row) if row is not None else None

    def get_latest_pending_proposal(self, user_id: str) -> ProposalRecord | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM proposals WHERE user_id = ? AND status = 'pending' "
                "ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            return self._row_to_proposal(row) if row is not None else None

    def claim_proposal_for_publish(
        self,
        proposal_id: str,
        user_id: str,
        max_age_sec: int = 172_800,
    ) -> ProposalRecord | None:
        now = int(time.time())
        min_created = now - max_age_sec if max_age_sec > 0 else 0
        with self._tx(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE proposals SET status = 'publishing', updated_at = ? "
                "WHERE id = ? AND user_id = ? AND status = 'pending' AND created_at >= ?",
                (now, proposal_id, user_id, min_created),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return self._row_to_proposal(row)

    def approve_latest_pending_from_chat_record(
        self, user_id: str
    ) -> tuple[str, str | None] | None:
        now = int(time.time())
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, card_out_track_id FROM proposals "
                "WHERE user_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE proposals SET status = 'approved', updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (now, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            return str(row["id"]), row["card_out_track_id"]

    def approve_latest_pending_from_chat(self, user_id: str) -> str | None:
        res = self.approve_latest_pending_from_chat_record(user_id)
        return res[1] if res is not None else None

    def finish_proposal(
        self,
        proposal_id: str,
        status: Literal["approved", "dismissed", "partial_failed", "pending"],
        error: str | None = None,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE proposals SET status = ?, updated_at = ?, error = ? WHERE id = ?",
                (status, int(time.time()), error, proposal_id),
            )

    def get_watermark(self, user_id: str) -> WatcherWatermark:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM watcher_state WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return WatcherWatermark(user_id=user_id)
            return WatcherWatermark(
                user_id=row["user_id"],
                last_reviewed_workout_end_ts=row["last_reviewed_workout_end_ts"],
                last_morning_report_date=row["last_morning_report_date"],
                morning_sleep_first_seen_ts=row["morning_sleep_first_seen_ts"],
                morning_sleep_date=row["morning_sleep_date"],
                last_report_path=row["last_report_path"],
            )

    def save_watermark(self, wm: WatcherWatermark) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO watcher_state (
                    user_id, last_reviewed_workout_end_ts, last_morning_report_date,
                    morning_sleep_first_seen_ts, morning_sleep_date, last_report_path
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    last_reviewed_workout_end_ts = excluded.last_reviewed_workout_end_ts,
                    last_morning_report_date = excluded.last_morning_report_date,
                    morning_sleep_first_seen_ts = excluded.morning_sleep_first_seen_ts,
                    morning_sleep_date = excluded.morning_sleep_date,
                    last_report_path = excluded.last_report_path
                """,
                (
                    wm.user_id,
                    wm.last_reviewed_workout_end_ts,
                    wm.last_morning_report_date,
                    wm.morning_sleep_first_seen_ts,
                    wm.morning_sleep_date,
                    wm.last_report_path,
                ),
            )

    def can_send_alert(
        self, user_id: str, alert_key: str, now_ts: int, cooldown_sec: int = 43200
    ) -> bool:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT last_sent_ts FROM alert_throttle WHERE user_id = ? AND alert_key = ?",
                (user_id, alert_key),
            ).fetchone()
            return row is None or (now_ts - row["last_sent_ts"]) >= cooldown_sec

    def record_alert_sent(self, user_id: str, alert_key: str, now_ts: int) -> None:
        with self._tx(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO alert_throttle (user_id, alert_key, last_sent_ts)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, alert_key) DO UPDATE SET last_sent_ts = excluded.last_sent_ts
                """,
                (user_id, alert_key, now_ts),
            )

    def should_send_alert(
        self, user_id: str, alert_key: str, now_ts: int, cooldown_sec: int = 43200
    ) -> bool:
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                "SELECT last_sent_ts FROM alert_throttle WHERE user_id = ? AND alert_key = ?",
                (user_id, alert_key),
            ).fetchone()
            if row is not None and (now_ts - row["last_sent_ts"]) < cooldown_sec:
                return False
            conn.execute(
                """
                INSERT INTO alert_throttle (user_id, alert_key, last_sent_ts)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, alert_key) DO UPDATE SET last_sent_ts = excluded.last_sent_ts
                """,
                (user_id, alert_key, now_ts),
            )
            return True
