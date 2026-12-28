from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class GlobalSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    cli_backend: Literal["agy", "gemini", "claude", "opencode", "custom"] = "agy"
    agy_bin: str = "agy"
    agy_fast_model: str = "gemini-4-hydrogen-medium"
    agy_smart_model: str = "gemini-4-carbon-high"

    gemini_bin: str = "gemini"
    gemini_fast_model: str = "gemini-2.5-flash"
    gemini_smart_model: str = "gemini-2.5-pro"

    claude_bin: str = "claude"
    opencode_url: str = "http://127.0.0.1:4096"
    opencode_password: str = ""
    custom_cli_cmd_template: str = ""

    dingtalk_client_id: str = ""
    dingtalk_client_secret: str = ""
    dingtalk_robot_code: str = ""
    dingtalk_ai_card_template_id: str = ""
    dingtalk_proposal_card_template_id: str = ""

    zeppbridge_cli_bin: str = "zeppbridge-cli"
    zeppbridge_mcp_bin: str = "zeppbridge-mcp"

    sync_interval_minutes: int = 10
    workout_debounce_minutes: int = 20
    workout_merge_gap_minutes: int = 45
    morning_wait_minutes: int = 30
    morning_fallback_hour: int = 10
    session_max_turns: int = 25

    https_proxy: str = ""
    no_proxy: str = (
        "localhost,127.0.0.1,100.64.0.0/10,.ts.net,.dingtalk.com,.alicdn.com,"
        ".zepp.com,.huami.com,.qq.com,.jianguoyun.com,.163.com"
    )


class TerminalConfig(BaseModel):
    kind: Literal["dingtalk"] = "dingtalk"
    staff_id: str
    caldav_url: str = "https://calendar.dingtalk.com"
    caldav_username: str = ""
    caldav_password: str = ""
    calendar_name: str = "训练计划"


class WatchConfig(BaseModel):
    kind: Literal["zepp", "apple_watch"] = "zepp"
    model: str = "Amazfit T-Rex 3"
    data_dir: str = "zepp-data"

    def resolved_data_dir(self, user_root: Path) -> Path:
        p = Path(self.data_dir)
        return p if p.is_absolute() else user_root / p


class ScaleConfig(BaseModel):
    kind: Literal["zepp_and_manual", "mijia_scale", "apple_health_scale"] = "zepp_and_manual"


class UserProfile(BaseModel):
    user_id: str
    display_name: str = ""
    timezone: str = "Asia/Shanghai"
    terminal: TerminalConfig
    watch: WatchConfig = Field(default_factory=WatchConfig)
    scale: ScaleConfig = Field(default_factory=ScaleConfig)
    root_dir: Path = Field(default_factory=lambda: Path("."))

    @property
    def memory_dir(self) -> Path:
        return self.root_dir / "memory"

    @property
    def reports_dir(self) -> Path:
        return self.root_dir / "reports"

    @property
    def uploads_dir(self) -> Path:
        return self.root_dir / "uploads"

    @property
    def athlete_profile_path(self) -> Path:
        return self.memory_dir / "athlete_profile.md"

    @property
    def body_metrics_path(self) -> Path:
        return self.memory_dir / "body_metrics.csv"

    @property
    def strength_progression_path(self) -> Path:
        return self.memory_dir / "strength_progression.md"

    @property
    def watch_data_dir(self) -> Path:
        return self.watch.resolved_data_dir(self.root_dir)


def load_settings(env_file: Path | None = None) -> GlobalSettings:
    if env_file is not None:
        return GlobalSettings(_env_file=env_file if env_file.exists() else None)
    return GlobalSettings()


def load_users(root: Path) -> dict[str, UserProfile]:
    users_dir = root / "users"
    result: dict[str, UserProfile] = {}
    if not users_dir.exists():
        return result
    for entry in sorted(users_dir.iterdir()):
        if not entry.is_dir():
            continue
        profile_file = entry / "profile.yaml"
        if not profile_file.is_file():
            continue
        raw = yaml.safe_load(profile_file.read_text(encoding="utf-8")) or {}
        raw.setdefault("user_id", entry.name)
        raw["root_dir"] = entry
        profile = UserProfile.model_validate(raw)
        result[profile.user_id] = profile
    return result
