from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import AliasChoices, BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class GlobalSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    cli_backend: Literal["dsh", "agy", "gemini", "claude", "opencode", "custom"] = "dsh"

    dsh_bin: str = Field(
        default="dsh",
        validation_alias=AliasChoices("BODYPILOT_DSH_BIN", "dsh_bin"),
    )
    dsh_fast_model: str = Field(
        default="deepseek-flash",
        validation_alias=AliasChoices("BODYPILOT_DSH_FAST_MODEL", "dsh_fast_model"),
    )
    dsh_smart_model: str = Field(
        default="deepseek-flash",
        validation_alias=AliasChoices("BODYPILOT_DSH_SMART_MODEL", "dsh_smart_model"),
    )
    dsh_vision_model: str = Field(
        default="deepseek-flash",
        validation_alias=AliasChoices("BODYPILOT_DSH_VISION_MODEL", "dsh_vision_model"),
    )
    dsh_vision_capable_models: str = Field(
        default="deepseek-flash",
        validation_alias=AliasChoices(
            "BODYPILOT_DSH_VISION_CAPABLE_MODELS", "dsh_vision_capable_models"
        ),
    )
    dsh_use_account: bool = Field(
        default=False,
        validation_alias=AliasChoices("BODYPILOT_DSH_USE_ACCOUNT", "dsh_use_account"),
    )
    dsh_enable_web: bool = Field(
        default=True,
        validation_alias=AliasChoices("BODYPILOT_DSH_ENABLE_WEB", "dsh_enable_web"),
    )
    dsh_home: str = Field(
        default="",
        validation_alias=AliasChoices("BODYPILOT_DSH_HOME", "dsh_home"),
    )
    dsh_runtime_patch: str = Field(
        default="deploy/dsh_runtime.patch.yml",
        validation_alias=AliasChoices("BODYPILOT_DSH_RUNTIME_PATCH", "dsh_runtime_patch"),
    )
    dsh_mcp_patch: str = Field(
        default="deploy/dsh_mcp.patch.yml",
        validation_alias=AliasChoices("BODYPILOT_DSH_MCP_PATCH", "dsh_mcp_patch"),
    )
    deepseek_api_key: str = ""
    deepseek_base_url: str = Field(
        default="",
        validation_alias=AliasChoices(
            "BODYPILOT_DSH_BASE_URL", "DEEPSEEK_BASE_URL", "deepseek_base_url"
        ),
    )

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

    sync_interval_minutes: int = Field(default=10, gt=0)
    workout_debounce_minutes: int = Field(default=20, ge=0)
    workout_merge_gap_minutes: int = Field(default=45, gt=0)
    morning_wait_minutes: int = Field(default=30, ge=0)
    morning_fallback_hour: int = Field(default=10, ge=0, le=23)
    session_max_turns: int = Field(default=25, gt=0)
    upload_retention_hours: int = Field(default=24, ge=0)
    trace_enabled: bool = True
    trace_retention_days: int = Field(default=30, ge=0)

    https_proxy: str = Field(
        default="",
        validation_alias=AliasChoices("BODYPILOT_HTTPS_PROXY", "HTTPS_PROXY", "https_proxy"),
    )
    no_proxy: str = Field(
        default=(
            "localhost,127.0.0.1,100.64.0.0/10,.ts.net,.dingtalk.com,.alicdn.com,"
            ".zepp.com,.huami.com,.qq.com,.jianguoyun.com,.163.com,.deepseek.com,.deepseeksvc.com"
        ),
        validation_alias=AliasChoices("BODYPILOT_NO_PROXY", "NO_PROXY", "no_proxy"),
    )


class TerminalConfig(BaseModel):
    kind: Literal["dingtalk"] = "dingtalk"
    staff_id: str
    caldav_url: str = "https://calendar.dingtalk.com"
    caldav_username: str = ""
    caldav_password: str = ""
    calendar_name: str = "训练计划"

    @field_validator("staff_id", "calendar_name")
    @classmethod
    def _validate_non_empty_str(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("must not be empty")
        return cleaned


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

    @field_validator("user_id")
    @classmethod
    def _validate_user_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or not _USER_ID_RE.fullmatch(cleaned):
            raise ValueError(
                f"Invalid user_id {v!r}; expected identifier matching {_USER_ID_RE.pattern}"
            )
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str) -> str:
        cleaned = v.strip()
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Invalid IANA timezone: {v!r}") from exc
        return cleaned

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
    def traces_dir(self) -> Path:
        return self.root_dir / "traces"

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
    seen_staff_ids: dict[str, str] = {}
    if not users_dir.exists():
        return result
    for entry in sorted(users_dir.iterdir()):
        if not entry.is_dir():
            continue
        profile_file = entry / "profile.yaml"
        if not profile_file.is_file():
            continue
        raw = yaml.safe_load(profile_file.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Profile {profile_file} must contain a YAML mapping")
        raw.setdefault("user_id", entry.name)
        raw["root_dir"] = entry
        profile = UserProfile.model_validate(raw)
        if profile.user_id in result:
            raise ValueError(f"Duplicate user_id {profile.user_id!r} in {profile_file}")
        prev_uid = seen_staff_ids.get(profile.terminal.staff_id)
        if prev_uid is not None:
            raise ValueError(
                f"Duplicate terminal.staff_id {profile.terminal.staff_id!r} "
                f"shared by users {prev_uid!r} and {profile.user_id!r}"
            )
        seen_staff_ids[profile.terminal.staff_id] = profile.user_id
        result[profile.user_id] = profile
    return result
