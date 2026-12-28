# BodyPilot 轻量轨迹采集 — 简短设计文档

> **变更规模**：小改动（轻量采集模块 + 3 处低侵入埋点，零新第三方依赖）  
> **目标场景**：本地 SSH 直连家庭服务器，让外部强模型直接读取 `users/<user_id>/traces/` 日志，对照 `AGENTS.md` 与 `SKILL.md` 诊断问题并校准提示词。

---

## 一、意图与目标（Intent & Goals）

### 意图
BodyPilot 当前通过可插拔 CLI 后端（`agy` / `claude` / `gemini` / `opencode` / `custom`）驱动晨报、练后复盘与钉钉前台对话，但流式事件消费完即丢弃，缺少可供外部强模型复盘的完整运行轨迹。本次补充极薄、去噪、跨 CLI 统一的纯文本轨迹采集，保留最关键的输入、工具调用、输出与审批反馈信号。

### Goals
1. **全路径静默采集**：同时覆盖后台自动晨报（`morning`）、后台练后复盘（`workout`）与钉钉前台聊天（`chat`），且兼容所有已支持及未来接入的 CLI 后端（含 `dsh`）。
2. **纯文本自包含、SSH 直读友好**：按用户与自然日落盘为 `users/<user_id>/traces/YYYY-MM-DD.jsonl`（与 `memory/`、`reports/`、`uploads/` 同级隔离），外部大模型直接读文件即可看到全貌，无需查二进制 SQLite。
3. **可追溯版本与反馈信号**：
   - 每条轮次记录（`turn`）附带当前生效提示词指纹 `skill_sha`（`AGENTS.md` + `.agents/skills/bodypilot-coach/SKILL.md` 短 SHA-256）；
   - 后台任务关联 `proposal_id`；用户点击卡片批准/忽略、提案校验或发布失败、以及聊天内确认同步时，向同一用户当天 JSONL 追加一条极短的 `proposal_outcome` 反馈事件。
4. **去噪、可控与零故障放大**：
   - 不落盘逐字 `text_delta` 碎片，仅记录结构化 `tool_steps`（工具名、参数摘要、成功/报错）与最终完整回复；
   - `.env` 提供开关 `TRACE_ENABLED`（默认 `true`）与保留天数 `TRACE_RETENTION_DAYS`（默认 `30`），按天自动清理过期文件；
   - 任何写盘/清理异常仅记 warning，**绝不阻塞或影响**正常对话、复盘与日历同步。
5. **隐私防误提交**：将 `users/*/traces/` 加入 `.gitignore`。

### Non-Goals
- 本次不做一键导出 Markdown 诊断包 CLI 脚本（后续按需再加）。
- 不引入 Langfuse / Phoenix / OpenTelemetry Collector 等独立服务或第三方 Python 依赖。
- 不修改 `state/bodypilot.db` 表结构，不向 SQLite 写入大文本轨迹。

### Anti-Goals
- 写日志失败导致钉钉无回复、晨报漏发或提案审批中断。
- 日志里塞入 CalDAV 密码、钉钉 AppSecret 或逐字流式碎片噪音。
- 破坏现有 `CLIBackend` 协议向后兼容性（导致现有测试与自定义 mock 后端失效）。

---

## 二、方案对比与选型（Approaches）

| 方案 | 做法 | 权衡 | 结论 |
| :--- | :--- | :--- | :--- |
| **方案 A（采用）** | 新增 `app/traces.py`，在调用出口（`watcher.py`、`dingtalk.py`、`actions.py`）采集并按用户按天写入 `users/<user_id>/traces/YYYY-MM-DD.jsonl` | 完整拿到 `user_id`、`trigger`、`proposal_id` 与审批反馈；纯文本直读极适合 SSH 让大模型直接分析；按用户物理隔离；比纯底层代理多 3 处轻量调用 | **采用** |
| **方案 B** | 写入 `state/bodypilot.db` 新增 `traces` 表 | 方便与 `proposals` 联表查询，但大文本易使状态库膨胀、不易直接文本阅读，也不符合现有多用户目录隔离 | 放弃 |
| **方案 C** | 仅在 `app/backends.py` 外层包代理写全局 JSONL | 改动最少，但拿不到 `user_id`、精确 `trigger` 与 `proposal_id`/审批结果，后续筛选失败样本困难 | 放弃 |

---

## 三、核心设计明细（Decided Design）

### 1. 目录与配置
- 落盘路径：`users/<user_id>/traces/YYYY-MM-DD.jsonl`（在 `UserProfile` 增加 `traces_dir` 属性；按用户本地 `timezone` 切分自然日）。
- 配置项（`GlobalSettings` & `.env.example`）：
  - `TRACE_ENABLED=true`
  - `TRACE_RETENTION_DAYS=30`（`>= 0`，`0` 表示不自动清理；定期在 `SyncWatcher.run_user_cycle` 与写盘顺手触发安全清理，只删匹配 `YYYY-MM-DD.jsonl` 的普通文件，跳过软链）。
- `.gitignore` 新增：`users/*/traces/`。

### 2. JSONL 事件结构（两类记录，每行 1 个紧凑 JSON）

**① 对话/任务轮次记录（`event_type: "turn"`）**：
```json
{
  "event_type": "turn",
  "trace_id": "tr_a1b2c3d4e5f6",
  "ts": "2026-12-28T19:30:12+08:00",
  "user_id": "me",
  "trigger": "workout",
  "mode": "proposal_only",
  "tier": "smart",
  "backend": "agy",
  "model": "gemini-4-carbon-high",
  "session_id": null,
  "skill_sha": "9f86d081884c",
  "duration_ms": 8420,
  "prompt": "[AUTO_WORKOUT_REVIEW] ...",
  "attachments": ["upload_1735385000_0_ab12cd.jpg"],
  "tool_steps": [
    {"tool": "zeppbridge/get_training_context", "ok": true, "args_preview": "{...}", "error": null}
  ],
  "response": "...",
  "proposal_id": "7f3c9a12b4e0",
  "proposal_parsed": true,
  "usage": {"input_tokens": 12400, "cache_read_tokens": 9800, "output_tokens": 920},
  "error": null
}
```

**② 提案审批反馈记录（`event_type: "proposal_outcome"`）**：
```json
{
  "event_type": "proposal_outcome",
  "ts": "2026-12-28T19:35:04+08:00",
  "user_id": "me",
  "proposal_id": "7f3c9a12b4e0",
  "status": "approved",
  "source": "card",
  "detail": "✅ 已同步手表与手机日历。"
}
```
（`status` 覆盖 `approved` / `dismissed` / `partial_failed`；`source` 覆盖 `card` / `chat`。）

### 3. 模块边界与向后兼容
- **`app/traces.py`**（新增）：
  - `compute_skill_sha(root_dir)`：对 `AGENTS.md` 与 `.agents/skills/bodypilot-coach/SKILL.md` 计算 12 位短 SHA-256（缺文件不报错）。
  - `TurnTraceCollector`：在流式消费 `BackendEvent` 期间收集 `tool_steps`（从 `ev.raw` 提取截断后的参数/报错摘要，单条参数预览上限 300 字符）、`usage`（兼容 `agy` / `claude` / `gemini` / OpenAI 常见 `usage` 字段）、最终文本与耗时。
  - `TraceRecorder`：提供 `record_turn(...)`、`record_proposal_outcome(...)`、`cleanup_expired_traces(...)`，内部统一 `try/except OSError` 吞掉写盘异常仅记 warning。
- **`app/backends.py`**（微调）：仅补充从 `result` 事件中顺手透传 `usage`（放到 `BackendEvent.raw` 已存在，必要时提供辅助解析函数，不改变 `CLIBackend` 签名与现有事件语义）。
- **`app/watcher.py` / `app/providers/terminal/dingtalk.py` / `app/actions.py` / `app/main.py`**：
  - `trace_recorder: TraceRecorder | None = None` 均作为**可选默认参数**注入（`CoachRuntime.from_root` 中按配置装配），保证现有单元测试无需修改即可全量通过。

### 4. 留给实现阶段决定的细节
- `usage` 字段在不同 CLI（`agy`、`claude`、`gemini`、`custom`）JSON 结构下的字段名归一化映射；
- `approve_latest_pending_from_chat` 返回 `proposal_id` 以便记录 `source="chat"` 的审批反馈（保持 `mark_latest_approved_from_chat` 返回值兼容现有调用与测试）。
