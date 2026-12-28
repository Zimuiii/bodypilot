from pathlib import Path

import yaml

from app.config import load_settings, load_users
from app.state import StateStore


def test_load_settings_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CLI_BACKEND", raising=False)
    settings = load_settings(env_file=tmp_path / "missing.env")
    assert settings.cli_backend == "agy"
    assert settings.agy_fast_model == "gemini-4-hydrogen-medium"
    assert settings.agy_smart_model == "gemini-4-carbon-high"
    assert settings.sync_interval_minutes == 10
    assert settings.workout_debounce_minutes == 20
    assert settings.workout_merge_gap_minutes == 45
    assert settings.session_max_turns == 25


def test_load_users_and_isolation(tmp_path: Path):
    u1 = tmp_path / "users" / "me"
    u1.mkdir(parents=True)
    (u1 / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "user_id": "me",
                "display_name": "Me",
                "timezone": "Asia/Shanghai",
                "terminal": {
                    "kind": "dingtalk",
                    "staff_id": "staff_001",
                    "caldav_url": "https://calendar.dingtalk.com",
                    "caldav_username": "u",
                    "caldav_password": "p",
                    "calendar_name": "训练计划",
                },
                "watch": {"kind": "zepp", "model": "Amazfit T-Rex 3", "data_dir": "zepp-data"},
                "scale": {"kind": "zepp_and_manual"},
            }
        ),
        encoding="utf-8",
    )
    users = load_users(tmp_path)
    assert "me" in users
    assert users["me"].terminal.staff_id == "staff_001"
    assert users["me"].watch.resolved_data_dir(u1) == u1 / "zepp-data"
    assert users["me"].memory_dir == u1 / "memory"
    assert users["me"].reports_dir == u1 / "reports"
    assert users["me"].uploads_dir == u1 / "uploads"


def test_proposal_atomic_claim_and_supersede(tmp_path: Path):
    store = StateStore(tmp_path / "coach_ui.db")
    store.init_db()
    p1 = store.create_proposal("me", "plan 1", '{"events": []}', "track_1")
    p2 = store.create_proposal("me", "plan 2", '{"events": []}', "track_2")
    p_other = store.create_proposal("partner", "partner plan", '{"events": []}', "track_p")

    assert store.get_proposal(p1.id).status == "superseded"
    assert store.get_proposal(p_other.id).status == "pending"
    assert store.claim_proposal_for_publish(p1.id, "me") is None
    assert store.claim_proposal_for_publish(p2.id, "partner") is None

    claimed = store.claim_proposal_for_publish(p2.id, "me")
    assert claimed is not None and claimed.status == "publishing"
    assert store.claim_proposal_for_publish(p2.id, "me") is None

    store.finish_proposal(p2.id, "approved")
    assert store.get_proposal(p2.id).status == "approved"
    assert store.get_latest_pending_proposal("me") is None


def test_session_watermark_and_alert_throttle_12h(tmp_path: Path):
    store = StateStore(tmp_path / "coach_ui.db")
    store.init_db()

    assert store.get_session("me") is None
    store.upsert_session("me", "conv_1", turn_count=3, rotated_at=1000)
    sess = store.get_session("me")
    assert sess is not None and sess.session_id == "conv_1" and sess.turn_count == 3

    wm = store.get_watermark("me")
    assert wm.last_reviewed_workout_end_ts == 0
    wm.last_reviewed_workout_end_ts = 1798390200
    wm.last_morning_report_date = "2026-12-28"
    store.save_watermark(wm)
    loaded_wm = store.get_watermark("me")
    assert loaded_wm.last_reviewed_workout_end_ts == 1798390200
    assert loaded_wm.last_morning_report_date == "2026-12-28"

    assert store.should_send_alert("me", "zepp_auth_expired", now_ts=1000) is True
    assert store.should_send_alert("me", "zepp_auth_expired", now_ts=1000 + 3600) is False
    assert store.should_send_alert("me", "zepp_auth_expired", now_ts=1000 + 43201) is True
