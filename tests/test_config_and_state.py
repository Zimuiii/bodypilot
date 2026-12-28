import sqlite3
from pathlib import Path

import yaml

from app.backends import find_dsh_forbidden_env_keys
from app.config import GlobalSettings, load_settings, load_users
from app.state import StateStore

ROOT = Path(__file__).resolve().parents[1]


def test_load_settings_defaults(tmp_path: Path, monkeypatch):
    for key in (
        "CLI_BACKEND",
        "BODYPILOT_DSH_BIN",
        "BODYPILOT_DSH_FAST_MODEL",
        "BODYPILOT_DSH_SMART_MODEL",
        "BODYPILOT_DSH_VISION_MODEL",
        "BODYPILOT_DSH_USE_ACCOUNT",
        "BODYPILOT_DSH_ENABLE_WEB",
        "BODYPILOT_HTTPS_PROXY",
        "HTTPS_PROXY",
        "BODYPILOT_NO_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(key, raising=False)
    settings = load_settings(env_file=tmp_path / "missing.env")
    assert settings.cli_backend == "dsh"
    assert ".deepseek.com" in settings.no_proxy and ".deepseeksvc.com" in settings.no_proxy
    assert settings.dsh_bin == "dsh"
    assert settings.dsh_fast_model == "deepseek-flash"
    assert settings.dsh_smart_model == "deepseek-flash"
    assert settings.dsh_vision_model == "deepseek-flash"
    assert settings.dsh_use_account is False
    assert settings.dsh_enable_web is True
    assert settings.dsh_runtime_patch == "deploy/dsh_runtime.patch.yml"
    assert settings.dsh_mcp_patch == "deploy/dsh_mcp.patch.yml"
    assert settings.agy_fast_model == "gemini-4-hydrogen-medium"
    assert settings.agy_smart_model == "gemini-4-carbon-high"
    assert settings.sync_interval_minutes == 10
    assert settings.workout_debounce_minutes == 20
    assert settings.workout_merge_gap_minutes == 45
    assert settings.session_max_turns == 25


def test_env_aliases_and_env_example_dsh_hygiene(tmp_path: Path, monkeypatch):
    # .env.example MUST never contain dsh-forbidden bootstrap keys (HTTPS_PROXY, NO_PROXY, DSH_*).
    assert find_dsh_forbidden_env_keys(ROOT / ".env.example") == []

    for key in (
        "CLI_BACKEND",
        "BODYPILOT_DSH_SMART_MODEL",
        "BODYPILOT_DSH_VISION_MODEL",
        "BODYPILOT_DSH_USE_ACCOUNT",
        "BODYPILOT_DSH_ENABLE_WEB",
        "BODYPILOT_DSH_BASE_URL",
        "DEEPSEEK_BASE_URL",
        "BODYPILOT_HTTPS_PROXY",
        "HTTPS_PROXY",
        "BODYPILOT_NO_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "CLI_BACKEND=dsh",
                "DEEPSEEK_API_KEY=sk-test-123",
                "BODYPILOT_DSH_SMART_MODEL=deepseek-v4-pro",
                "BODYPILOT_DSH_VISION_MODEL=deepseek-flash",
                "BODYPILOT_DSH_USE_ACCOUNT=true",
                "BODYPILOT_DSH_ENABLE_WEB=false",
                "BODYPILOT_DSH_BASE_URL=http://127.0.0.1:9999/anthropic",
                "BODYPILOT_HTTPS_PROXY=http://127.0.0.1:7890",
                "BODYPILOT_NO_PROXY=localhost,127.0.0.1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert find_dsh_forbidden_env_keys(env_file) == []

    s = load_settings(env_file=env_file)
    assert s.cli_backend == "dsh"
    assert s.deepseek_api_key == "sk-test-123"
    assert s.dsh_smart_model == "deepseek-v4-pro"
    assert s.dsh_vision_model == "deepseek-flash"
    assert s.dsh_use_account is True
    assert s.dsh_enable_web is False
    assert s.deepseek_base_url == "http://127.0.0.1:9999/anthropic"
    assert s.https_proxy == "http://127.0.0.1:7890"
    assert s.no_proxy == "localhost,127.0.0.1"

    # Systemd process env HTTPS_PROXY / NO_PROXY / DEEPSEEK_BASE_URL fallback still works
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:8080")
    monkeypatch.setenv("NO_PROXY", ".internal")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://proxy.example/anthropic")
    s_env = load_settings(env_file=tmp_path / "missing.env")
    assert s_env.https_proxy == "http://10.0.0.1:8080"
    assert s_env.no_proxy == ".internal"
    assert s_env.deepseek_base_url == "https://proxy.example/anthropic"

    # Python keyword arguments still work directly
    s_kw = GlobalSettings(
        _env_file=None,
        cli_backend="agy",
        dsh_smart_model="deepseek-v4-pro",
        https_proxy="http://kw.example:8080",
    )
    assert s_kw.cli_backend == "agy"
    assert s_kw.dsh_smart_model == "deepseek-v4-pro"
    assert s_kw.https_proxy == "http://kw.example:8080"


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


def test_state_store_migrates_legacy_sessions_and_isolates_backends(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            user_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            turn_count INTEGER NOT NULL DEFAULT 0,
            rotated_at INTEGER NOT NULL
        );
        INSERT INTO sessions VALUES ('me', 'conv_legacy_agy', 7, 1700000000);
        CREATE TABLE proposals (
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
        INSERT INTO proposals VALUES (
            'p_keep', 'me', 'keep me', '{}', 'pending', 'track_keep', 1700000000, 1700000000, NULL
        );
        CREATE TABLE watcher_state (
            user_id TEXT PRIMARY KEY,
            last_reviewed_workout_end_ts INTEGER NOT NULL DEFAULT 0,
            last_morning_report_date TEXT NOT NULL DEFAULT '',
            morning_sleep_first_seen_ts INTEGER NOT NULL DEFAULT 0,
            morning_sleep_date TEXT NOT NULL DEFAULT '',
            last_report_path TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO watcher_state VALUES ('me', 1700000100, '2026-12-27', 0, '', '');
        CREATE TABLE alert_throttle (
            user_id TEXT NOT NULL,
            alert_key TEXT NOT NULL,
            last_sent_ts INTEGER NOT NULL,
            PRIMARY KEY (user_id, alert_key)
        );
        INSERT INTO alert_throttle VALUES ('me', 'zepp_auth_expired', 1700000200);
        """
    )
    conn.commit()
    conn.close()

    store = StateStore(db_path)
    store.init_db()
    # Second init_db must be idempotent
    store.init_db()

    # Legacy row preserved under backend='agy', while 'dsh' starts fresh
    agy_sess = store.get_session("me", backend="agy")
    assert agy_sess is not None
    assert agy_sess.session_id == "conv_legacy_agy"
    assert agy_sess.turn_count == 7
    assert agy_sess.backend == "agy"
    assert agy_sess.has_images is False
    assert store.get_session("me", backend="dsh") is None

    # Saving dsh session never overwrites agy session
    store.upsert_session("me", "session-dsh-1", 2, 1700000500, backend="dsh", has_images=True)
    dsh_sess = store.get_session("me", backend="dsh")
    assert dsh_sess is not None
    assert dsh_sess.session_id == "session-dsh-1"
    assert dsh_sess.has_images is True
    assert store.get_session("me", backend="agy").session_id == "conv_legacy_agy"

    # Existing proposals, watermarks, and alert throttle rows survived intact
    assert store.get_proposal("p_keep") is not None
    assert store.get_watermark("me").last_reviewed_workout_end_ts == 1700000100
    assert store.can_send_alert("me", "zepp_auth_expired", now_ts=1700000300) is False
