# BodyPilot

自托管私人健康助手与训练导师：基于 **家庭 Ubuntu 24.04 服务器（华硕 FX502VM 10~14W 低功耗）** + **Amazfit T-Rex 3（ZeppBridge v3.4.1+）** + **钉钉免费空团队 Stream 机器人** + **本地可插拔 AI CLI（默认 DeepSeek Harness `dsh`，完整保留 `agy` 无缝切换）**，构建“练完自动同步 → 防抖合并复盘 → 一键审批下发手表与手机日历”的个人训练闭环。

## 核心特性

- **两端彻底解耦**：
  - **第一端（开放能力与记忆）**：原生复用标准 `stdio` MCP（`ZeppBridge v3.4.1+` & `langmail/caldav-mcp`）+ `.agents/skills/bodypilot-coach/SKILL.md` + `AGENTS.md`（软链 `GEMINI.md` / `CLAUDE.md`）+ `users/<user_id>/` 本地纯文本/SQLite 记忆；
  - **第二端（极薄调度与守护）**：单进程 Python `asyncio` 服务（`dingtalk-stream` + `APScheduler` + 确定性 `ActionExecutor` + 可插拔 `CLIBackend`）。
- **默认 `dsh` + 随时热切 `agy` 等 CLI**：
  - 默认使用 DeepSeek Harness（`CLI_BACKEND=dsh`，默认 `DeepSeek API Key`，可选 `BODYPILOT_DSH_USE_ACCOUNT=true` 切账号态）；支持 `.env` 配置 `BODYPILOT_DSH_FAST_MODEL` / `BODYPILOT_DSH_SMART_MODEL` / `BODYPILOT_DSH_VISION_MODEL`（若主模型不支持识图如 `deepseek-v4-pro`，发图回合自动切 `VISION_MODEL` 跑隔离会话，避免锁死主会话）；默认开启内置联网工具 `tool-web`（可配 `BODYPILOT_DSH_ENABLE_WEB`）；
  - 改 `.env` 一行 `CLI_BACKEND=agy`（或 `gemini` / `claude` / `opencode` / `custom`）即可无缝切换，按 `(user_id, backend)` 独立隔离会话，零历史记忆损失。
- **三端独立插拔架构**：每个用户在 `users/<user_id>/profile.yaml` 独立配置 **个人终端（`terminal`）**、**手表（`watch`）**、**智能体重秤（`scale`）**；后续增加使用苹果手机/手表的家庭成员只需拉进同一个钉钉空团队即可按 `senderStaffId` 自动隔离。
- **健身房力量 + 有氧 + 骑行深度适配**：
  - **20 分钟练后静默防抖合并窗口**（`<45` 分钟间隔自动合并），避免“先撸铁 + 后跑步机”拆单打断；
  - **手表 + 手机双日历**：跑步/骑行自动下发 T-Rex 3 运动训练日历（`<=14` 字标题 + 7 天空窗防锁占位）；全量课表与力量动作明细同步至标准 CalDAV（钉钉 `calendar.dingtalk.com` / QQ 邮箱 / iCloud），自动进入小米/iPhone 系统日历并镜像至手表日程与练前 30 分钟提醒；
  - **严格审批门禁与隐私收口**：`dsh` 经 `deploy/dsh_runtime.patch.yml` 关闭会话日志上报（`session-log-deepseek`）与全部 shell 工具，并挂载同步守卫 `deploy/dsh_tool_guard.mjs` 限制写入仅落 `users/<id>/` 且在后台提案模式硬拦截手表/日历写工具；`agy` 保留 `--settings` 拒绝列表；
  - **冷启动建档 & 体成分识图**：首次对话引导完成身高/体重/器械/目标/伤病建档，支持直接发送体脂秤或 InBody 截图自动识图写入 `body_metrics.csv`；
  - **轻量轨迹采集**：按用户与自然日落盘去噪 JSONL 轨迹至 `users/<user_id>/traces/YYYY-MM-DD.jsonl`（含 Prompt 版本指纹 `skill_sha`、工具调用摘要、Token 用量与提案审批结果，`.env` 可配 `TRACE_ENABLED` / `TRACE_RETENTION_DAYS`），便于 SSH 直连复盘与优化提示词。

## 快速开始

### 1. 本地开发与测试（macOS / Linux）

```bash
uv sync --extra dev
uv run pytest -v
uv run ruff check app tests
```

### 2. 钉钉免费空团队 Stream 机器人准备（约 3 分钟）

1. 在钉钉免费创建一个个人空团队（无需企业认证），进入「钉钉开放平台 → 应用开发 → 企业内部应用 → 创建应用」。
2. 添加 **机器人** 能力，消息接收模式选择 **Stream 模式**（无需公网 IP、无需反代、支持原生 MiPush/APNs）。
3. 权限管理勾选：机器人单聊收发消息权限、`Card.Instance.Write`、`Card.Streaming.Write`；发布应用版本并将可见范围设为全员。
4. 在钉钉卡片平台参考 [`deploy/dingtalk_cards.example.json`](deploy/dingtalk_cards.example.json) 创建流式对话卡片与审批互动卡片模板。
5. 复制 `.env.example` 为 `.env` 并填入 `Client ID`、`Client Secret`、`RobotCode` 及卡片模板 ID；复制 `users/me/profile.yaml.example` 为 `users/me/profile.yaml`。
6. 在钉钉日历设置生成 **CalDAV 账号**（服务器 `calendar.dingtalk.com`），填入 `users/me/profile.yaml` 与小米系统日历（设置 → 日程导入 → CalDAV 账户导入，若后台刷新偏慢可配 `DAVx⁵`）。

### 3. Ubuntu 24.04（华硕 FX502VM）一键部署

```bash
sudo bash deploy/install_ubuntu.sh
```

脚本自动完成：
- Pascal GTX 1060 避坑（不装 `-open` 驱动、切 `prime-select intel` + `80-nvidia-pm.rules` PCI Runtime PM 断电）；
- CPU `powersave`、合盖不休眠（`logind.conf.d`）、60 秒熄屏、关闭 Wi-Fi 省电、华硕 60% 持久化电池限充服务；
- `systemd --user` linger + `bodypilot.service` 与按需 `bodypilot-vnc.service` 安装（实测优化待机功耗约 10W~14W，月耗电约 7.2~10.1 度）。

### 4. `ZeppBridge` 高级通道 30 秒按需续期

当收到钉钉「⚠️ Zepp 凭证已过期（退出码 3）」提醒时，WebVNC 仅监听 `127.0.0.1:6080`，通过 SSH 端口转发安全访问：

```bash
# 1. 服务器启动按需 WebVNC
systemctl --user start bodypilot-vnc.service

# 2. 在 Mac/PC 建立 SSH 本地端口转发后浏览器打开 http://127.0.0.1:6080/vnc.html 登录刷新凭证
ssh -L 6080:127.0.0.1:6080 <user>@<server-ip>

# 3. 完成后立即关闭 WebVNC，恢复零桌面内存占用
systemctl --user stop bodypilot-vnc.service
```

## 项目结构

```text
bodypilot/
├── AGENTS.md                           # 跨 CLI 统一入口（GEMINI.md / CLAUDE.md 软链至此）
├── .agents/skills/bodypilot-coach/     # 力量+有氧+骑行+双日历+建档+体测识图核心技能
├── app/
│   ├── main.py                         # 单进程守护入口（Stream + APScheduler + 优雅停机）
│   ├── config.py                       # 全局配置 + users/<id>/profile.yaml 三端加载
│   ├── state.py                        # SQLite WAL 原子提案状态机、会话轮转、告警限流
│   ├── backends.py                     # 可插拔 AI CLI 适配层（dsh/agy/gemini/claude/opencode/custom）
│   ├── traces.py                       # 零依赖按天 JSONL 轨迹采集与过期清理（含 skill_sha 与审批反馈）
│   ├── actions.py                      # 确定性提案校验、手表发布、CalDAV 同步与实时课表卡片
│   ├── watcher.py                      # 冷启动水位线 + 20m 练后合并防抖 + 晨间完备性门控
│   └── providers/
│       ├── terminal/                   # DingTalk Stream 终端 + RFC 5545 CalDAV 客户端
│       ├── watch/                      # ZeppBridge v3.4.1+ 适配（Phase 2 预留 Apple Watch）
│       └── scale/                      # Zepp 体成分 + 手动/识图 CSV 账本（Phase 2 预留米家秤）
├── deploy/                             # Ubuntu 24.04 脚本、systemd 单元、dsh patch/guard、MCP/agy/钉钉卡片示例
├── docs/superpowers/                   # 架构设计文档与 TDD 实施计划
├── users/me/                           # 个人档案与记忆模板（敏感配置已 gitignore）
└── tests/                              # pytest + pytest-asyncio 完整单元测试与回归套件
```
