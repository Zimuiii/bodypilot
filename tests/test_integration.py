from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml

from app.main import CoachRuntime
from app.providers.terminal.dingtalk import DingTalkAPIClient
from app.state import StateStore


class _MemEvent:
    def __init__(self, data: str, store: list[_MemEvent]) -> None:
        self.data = data
        self._store = store

    def delete(self) -> None:
        if self in self._store:
            self._store.remove(self)


class _MemCalendar:
    def __init__(self, name: str) -> None:
        self._name = name
        self.stored: list[_MemEvent] = []

    def get_display_name(self) -> str:
        return self._name

    def events(self) -> list[_MemEvent]:
        return list(self.stored)

    def search(self, start=None, end=None, event=True, expand=True) -> list[_MemEvent]:
        return list(self.stored)

    def save_event(self, ical: str) -> _MemEvent:
        ev = _MemEvent(ical, self.stored)
        self.stored.append(ev)
        return ev


class _MemDAVClient:
    def __init__(self, cal: _MemCalendar) -> None:
        self._cal = cal

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def principal(self):
        cal = self._cal

        class _P:
            def calendars(self_inner):
                return [cal]

        return _P()


@pytest.mark.asyncio
async def test_dingtalk_api_client_http_contracts_and_media_download(tmp_path: Path):
    recorded: list[tuple[str, str, Any]] = []
    token_calls = 0
    fail_card_deliver = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        url = str(request.url)
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, url, body))

        if url.endswith("/v1.0/oauth2/accessToken"):
            token_calls += 1
            return httpx.Response(200, json={"accessToken": "tok_test_1", "expireIn": 7200})

        if url.endswith("/v1.0/card/instances/createAndDeliver"):
            assert request.headers["x-acs-dingtalk-access-token"] == "tok_test_1"
            if fail_card_deliver:
                return httpx.Response(500, json={"message": "card service down"})
            return httpx.Response(200, json={"success": True})

        if url.endswith("/v1.0/card/streaming"):
            return httpx.Response(200, json={"success": True})

        if url.endswith("/v1.0/card/instances"):
            return httpx.Response(200, json={"success": True})

        if url.endswith("/v1.0/robot/oToMessages/batchSend"):
            return httpx.Response(200, json={"processQueryKey": "q1"})

        if url.endswith("/v1.0/robot/messageFiles/download"):
            code = body["downloadCode"]
            return httpx.Response(200, json={"downloadUrl": f"https://cdn.example/{code}"})

        if url == "https://cdn.example/png_ok":
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
                headers={"content-type": "application/octet-stream"},
            )
        if url == "https://cdn.example/webp_ok":
            return httpx.Response(
                200,
                content=b"RIFF\x12\x00\x00\x00WEBP" + b"\x00" * 16,
                headers={"content-type": "image/webp"},
            )
        if url == "https://cdn.example/too_big_hdr":
            return httpx.Response(
                200,
                content=b"x" * 10,
                headers={"content-length": "99999999"},
            )
        if url == "https://cdn.example/too_big_stream":
            return httpx.Response(200, content=b"\xff\xd8\xff" + b"a" * 2048)

        raise AssertionError(f"Unexpected request: {request.method} {url}")

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    api = DingTalkAPIClient(
        client_id="cid",
        client_secret="csec",
        robot_code="rc",
        ai_card_template_id="tpl_ai",
        proposal_card_template_id="tpl_prop",
        http_client=http_client,
    )
    try:
        # 1) Streaming card + error finalization updates card status flowStatus="5"
        track_ai = await api.create_and_deliver_card("staff_1", "标题", "思考中", streaming=True)
        assert track_ai.startswith("bp-")
        await api.stream_card_update(track_ai, "出错了", is_finalize=True, is_error=True)

        create_req = next(b for m, u, b in recorded if u.endswith("createAndDeliver"))
        assert create_req["cardTemplateId"] == "tpl_ai"
        assert create_req["cardData"]["cardParamMap"]["flowStatus"] == "1"
        assert create_req["openSpaceId"] == "dtv1.card//IM_ROBOT.staff_1"

        stream_req = next(b for m, u, b in recorded if u.endswith("/card/streaming"))
        assert stream_req["isFinalize"] is True and stream_req["isError"] is True

        status_req = next(b for m, u, b in recorded if u.endswith("/card/instances"))
        assert status_req["cardData"]["cardParamMap"]["flowStatus"] == "5"
        assert status_req["cardData"]["cardParamMap"]["actionsDisabled"] == "true"

        # 2) Proposal card delivery failure gracefully falls back to oTo markdown
        fail_card_deliver = True
        fallback_tid = await api.create_and_deliver_card(
            "staff_1", "提案", "复盘正文", proposal_id="prop_42"
        )
        assert fallback_tid == ""
        oto_reqs = [b for m, u, b in recorded if u.endswith("batchSend")]
        assert len(oto_reqs) == 1
        assert oto_reqs[0]["userIds"] == ["staff_1"]
        assert "复盘正文" in oto_reqs[0]["msgParam"]

        # Token fetched only ONCE and cached across all calls
        assert token_calls == 1

        # 3) Media download magic-bytes detection + size guard + .part cleanup
        p_png = await api.download_robot_media("png_ok", tmp_path / "upload_1.img")
        assert p_png.suffix == ".png" and p_png.is_file()
        assert not (tmp_path / "upload_1.part").exists()

        p_webp = await api.download_robot_media("webp_ok", tmp_path / "upload_2.img")
        assert p_webp.suffix == ".webp" and p_webp.is_file()

        with pytest.raises(ValueError, match="exceeds"):
            await api.download_robot_media("too_big_hdr", tmp_path / "upload_3.img", max_bytes=1024)
        assert not (tmp_path / "upload_3.part").exists()

        with pytest.raises(ValueError, match="exceeds"):
            await api.download_robot_media(
                "too_big_stream", tmp_path / "upload_4.img", max_bytes=1024
            )
        assert not (tmp_path / "upload_4.part").exists()
    finally:
        await api.aclose()


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.asyncio
async def test_coach_runtime_from_root_end_to_end_with_real_sqlite_and_stdio_mcp(tmp_path: Path):
    # 1) Create realistic fake executables (zeppbridge-cli, real stdio MCP server, agy 1.6.4)
    mcp_marker = tmp_path / "mcp_published.txt"
    agy_health_flag = tmp_path / "agy_healthy.txt"
    agy_health_flag.write_text("1", encoding="utf-8")

    fake_zepp_cli = _write_executable(
        tmp_path / "fake_zepp_cli.py",
        "import sys\nprint('{\"ok\": true}')\nsys.exit(0)\n",
    )

    # Real JSON-RPC 2.0 MCP stdio server speaking mcp protocol to mcp.client.stdio
    mcp_fail_flag = tmp_path / "mcp_fail.txt"
    mcp_fail_flag.write_text("0", encoding="utf-8")
    fake_zepp_mcp = _write_executable(
        tmp_path / "fake_zepp_mcp.py",
        f"""
import json, sys
from pathlib import Path

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "initialize":
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {{
                "protocolVersion": msg.get("params", {{}}).get("protocolVersion", "2024-11-05"),
                "capabilities": {{"tools": {{}}}},
                "serverInfo": {{"name": "fake-zeppbridge-mcp", "version": "3.4.1"}},
            }},
        }}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "tools/list":
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {{
                "tools": [
                    {{
                        "name": "publish_training_plan",
                        "description": "Publish drafted training plan",
                        "inputSchema": {{"type": "object", "properties": {{}}}},
                    }}
                ]
            }},
        }}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "tools/call":
        name = msg.get("params", {{}}).get("name")
        should_fail = Path({str(mcp_fail_flag)!r}).read_text().strip() == "1"
        if not should_fail:
            Path({str(mcp_marker)!r}).write_text(str(name), encoding="utf-8")
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {{
                "content": [
                    {{
                        "type": "text",
                        "text": "err.training_plan.needs_clear_confirmation"
                        if should_fail
                        else "published_ok",
                    }}
                ],
                "isError": should_fail,
            }},
        }}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
""",
    )

    fake_agy = _write_executable(
        tmp_path / "fake_agy.py",
        f"""
import json, sys
from pathlib import Path

if len(sys.argv) >= 3 and sys.argv[1] == "login" and sys.argv[2] == "--status":
    ok = Path({str(agy_health_flag)!r}).read_text().strip() == "1"
    print("logged in" if ok else "not logged in")
    sys.exit(0 if ok else 1)

proposal = {{
    "summary": "周三改为轻松跑 35m",
    "publish_watch": True,
    "calendar_changes": [
        {{
            "op": "upsert",
            "marker": "BP-PLAN:2026-12-30-1",
            "summary": "🏃有氧: Z2 轻松跑 35m",
            "description": "心率区间 Z2，热身 5 分钟",
            "start": "2026-12-30T19:00:00+08:00",
            "end": "2026-12-30T19:35:00+08:00",
            "alarm_minutes_before": 30,
        }}
    ],
}}
body = (
    "### 练后复盘\\n力量+有氧完成良好，建议周三安排轻松跑。\\n"
    "```proposal\\n" + json.dumps(proposal, ensure_ascii=False) + "\\n```"
)
print(json.dumps({{"event": "init", "conversation_id": "conv-e2e-1"}}))
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": body}}}}))
""",
    )

    # 2) Build project directory (.env, users/me/profile.yaml, athlete_profile.md, zepp.db)
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "CLI_BACKEND=agy",
                f"AGY_BIN={fake_agy}",
                f"ZEPPBRIDGE_CLI_BIN={fake_zepp_cli}",
                f"ZEPPBRIDGE_MCP_BIN={fake_zepp_mcp}",
                "DINGTALK_CLIENT_ID=cid_e2e",
                "DINGTALK_CLIENT_SECRET=csec_e2e",
                "DINGTALK_ROBOT_CODE=rc_e2e",
                "DINGTALK_AI_CARD_TEMPLATE_ID=tpl_ai",
                "DINGTALK_PROPOSAL_CARD_TEMPLATE_ID=tpl_prop",
                "WORKOUT_DEBOUNCE_MINUTES=20",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "zepp-data").mkdir(parents=True)
    (u_dir / "memory" / "athlete_profile.md").write_text(
        "---\ninitialized: true\nheight_cm: 178\nprimary_goal: 增肌减脂\n---\n",
        encoding="utf-8",
    )
    (u_dir / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "user_id": "me",
                "display_name": "主训练者",
                "timezone": "Asia/Shanghai",
                "terminal": {
                    "kind": "dingtalk",
                    "staff_id": "staff_e2e",
                    "caldav_url": "https://calendar.dingtalk.com",
                    "caldav_username": "u",
                    "caldav_password": "p",
                    "calendar_name": "训练计划",
                },
                "watch": {"kind": "zepp", "model": "Amazfit T-Rex 3", "data_dir": "zepp-data"},
                "scale": {"kind": "zepp_and_manual"},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    # Seed realistic zepp.db
    tz = ZoneInfo("Asia/Shanghai")
    base_ts = int(datetime(2026, 12, 28, 19, 0, tzinfo=tz).timestamp())
    db_path = u_dir / "zepp-data" / "zepp.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        f"""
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
        CREATE TABLE body_composition (
            date TEXT, weight_kg REAL, body_fat_pct REAL,
            muscle_kg REAL, visceral_fat REAL, bmr_kcal REAL
        );
        INSERT INTO workouts VALUES (
            'w_old', 'running', {base_ts - 86400}, {base_ts - 84600}, 30, '历史跑'
        );
        INSERT INTO body_composition VALUES ('2026-12-28', 74.1, 18.2, 34.5, 7.0, 1750);
        INSERT INTO training_plans VALUES ('2026-12-30', 'running', 'Z2 轻松跑 35m', 0);
        """
    )
    conn.commit()
    conn.close()

    # Pre-seed an interrupted publishing proposal to verify startup recovery
    pre_store = StateStore(tmp_path / "state" / "bodypilot.db")
    pre_store.init_db()
    stuck = pre_store.create_proposal("me", "stuck", "{}")
    assert pre_store.claim_proposal_for_publish(stuck.id, "me") is not None

    # 3) Wire CoachRuntime.from_root() and attach mock HTTP + in-memory CalDAV
    runtime = CoachRuntime.from_root(tmp_path)
    assert runtime.store.get_proposal(stuck.id).status == "partial_failed"

    http_calls: list[tuple[str, str, Any]] = []

    def dt_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        http_calls.append((request.method, url, body))
        if url.endswith("/v1.0/oauth2/accessToken"):
            return httpx.Response(200, json={"accessToken": "tok_e2e", "expireIn": 7200})
        return httpx.Response(200, json={"success": True})

    assert runtime.api_client is not None
    await runtime.api_client.aclose()
    runtime.api_client._http = httpx.AsyncClient(transport=httpx.MockTransport(dt_handler))

    mem_cal = _MemCalendar("训练计划")
    runtime.terminal.actions.calendars["me"]._dav_client_factory = lambda *a, **kw: _MemDAVClient(
        mem_cal
    )

    try:
        # Startup check passes when healthy, alerts when unhealthy
        ok, _ = await runtime.startup_checks()
        assert ok is True
        agy_health_flag.write_text("0", encoding="utf-8")
        ok_bad, _ = await runtime.startup_checks()
        assert ok_bad is False
        assert any(u.endswith("batchSend") for _, u, _ in http_calls)
        agy_health_flag.write_text("1", encoding="utf-8")

        # Cold-start cycle seeds watermark & syncs body_composition -> body_metrics.csv
        runtime.watcher.clock = lambda: float(base_ts)
        res_seed = await runtime.watcher.run_all_users()
        assert res_seed == {"me": "cold_start_seeded"}
        assert "74.1" in (u_dir / "memory" / "body_metrics.csv").read_text("utf-8")

        # Insert new strength + cardio pair and advance clock past 20m debounce
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO workouts VALUES (?, ?, ?, ?, ?, ?)",
            ("w_str", "strength", base_ts + 60, base_ts + 2460, 40, "胸背力量"),
        )
        conn.execute(
            "INSERT INTO workouts VALUES (?, ?, ?, ?, ?, ?)",
            ("w_run", "running", base_ts + 2760, base_ts + 4260, 25, "跑步机"),
        )
        conn.commit()
        conn.close()

        runtime.watcher.clock = lambda: float(base_ts + 4260 + 1260)
        res_review = await runtime.watcher.run_all_users()
        assert res_review == {"me": "workout_reviewed"}

        # Report archived & proposal created & proactive card delivered without raw JSON block
        reports = list((u_dir / "reports").glob("*-workout*.md"))
        assert len(reports) == 1
        pending = runtime.store.get_latest_pending_proposal("me")
        assert pending is not None and pending.card_out_track_id is not None

        card_deliver = next(b for _, u, b in http_calls if u.endswith("createAndDeliver"))
        assert "```proposal" not in card_deliver["cardData"]["cardParamMap"]["content"]
        assert card_deliver["cardData"]["cardParamMap"]["approveValue"] == f"approve:{pending.id}"

        # Approve via DingTalk card callback -> real stdio MCP + CalDAV + card status update
        cb_res = await runtime.terminal.handle_card_callback(
            staff_id="staff_e2e",
            action_value=f"approve:{pending.id}",
            out_track_id=pending.card_out_track_id,
        )
        assert cb_res["ok"] is True and cb_res["status"] == "approved"
        assert mcp_marker.read_text("utf-8") == "publish_training_plan"
        assert len(mem_cal.stored) == 1
        saved_ics = mem_cal.stored[0].data
        assert "[BP-PLAN:2026-12-30-1]" in saved_ics
        assert "DTSTART:20261230T110000Z" in saved_ics
        assert "-PT30M" in saved_ics
        assert any(u.endswith("/v1.0/card/instances") for _, u, _ in http_calls)
        assert runtime.store.get_proposal(pending.id).status == "approved"

        # Verify MCP tool error (isError=true over real mcp 2.x stdio) raises RuntimeError!
        mcp_fail_flag.write_text("1", encoding="utf-8")
        with pytest.raises(RuntimeError, match="needs_clear_confirmation"):
            await runtime.terminal.actions.watches["me"].publish_training_plan()
    finally:
        await runtime.api_client.aclose()


@pytest.mark.asyncio
async def test_coach_runtime_run_forever_graceful_shutdown(tmp_path: Path):
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "user_id": "me",
                "timezone": "Asia/Shanghai",
                "terminal": {"kind": "dingtalk", "staff_id": "staff_shut"},
            }
        ),
        encoding="utf-8",
    )
    runtime = CoachRuntime.from_root(tmp_path)

    # Stub health check & a stream client that mimics dingtalk_stream catching CancelledError
    async def _ok_health():
        return True, "ok"

    runtime.backend.health_check = _ok_health  # type: ignore[method-assign]
    started = asyncio.Event()

    class _StubbornStreamClient:
        async def start(self):
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(10)

    runtime.terminal.build_stream_client = lambda: _StubbornStreamClient()  # type: ignore[method-assign]

    stop_event = asyncio.Event()
    run_task = asyncio.create_task(runtime.run_forever(stop_event=stop_event))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    t0 = asyncio.get_running_loop().time()
    stop_event.set()
    await asyncio.wait_for(run_task, timeout=2.0)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 1.5
    assert runtime.api_client is not None and runtime.api_client._http.is_closed
