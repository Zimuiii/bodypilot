# Zepp AI 私人健康助手与训练导师 — 系统设计文档

> **文档状态**：最终设计稿（个人终端已切换为「钉钉免费空团队 Stream 机器人」，暂缓开工待用户通知）  
> **目标设备与环境**：一期为小米手机（钉钉免费空团队机器人 + 小米日历）+ Amazfit T-Rex 3 + 体测/体脂秤（预留二期扩展 iPhone + Apple Watch + 小米 S400）；家庭 Ubuntu 24.04 LTS 服务器（**华硕飞行堡垒 FX502VM**：`i7-7700HQ` / 16GB RAM / 1TB SSD / `GTX 1060` Optimus，优化待机约 **10W~14W / 7.2~10.1 度电/月**）  
> **核心架构原则**：高拓展性、高灵活性、低成本接入、两端解耦（跨 CLI 通用能力层 + 可插拔本地 CLI 外壳）

---

## 一、 项目意图与背景（Intent & Why）

为使用 **Zepp App + Amazfit T-Rex 3** 的个人训练者（日常运动结构为**“健身房力量训练 + 有氧 + 穿插少量骑行”**），利用闲置的 **华硕飞行堡垒 FX502VM** 改造为 7×24 小时家庭 Linux 服务器，搭建一套全自动、可随时对话调整的个人 AI 健康助手与训练导师系统：

1. **练完自动闭环**：服务器持续检测 Zepp 云端新同步的数据；发现新的运动记录或晨间睡眠/恢复数据后，自动调用 AI 结合历史基线做训练复盘、生成健康报告，并主动在钉钉单聊推送互动卡片与下一步训练计划微调提案。
2. **零维护随身聊天与卡片审批**：通过自建一个**钉钉免费空团队 + 企业内部应用 Stream 机器人**作为个人终端——**免公网 IP、免域名备案、免前端 PWA 开发、手机日常无需装或开 Tailscale（不与手机临时 VPN 冲突）**，随时发文字/语音/体脂秤截图与导师沟通方案、推迟或加练，并直接在卡片上点按钮确认同步。
3. **手表 + 手机双日历联动**：跑步与骑行结构化课表直接下发至 **T-Rex 3 运动训练日历**；包含健身房力量动作/组数/重量的全部排期同步写入 **标准 CalDAV 日历（钉钉官方 CalDAV `calendar.dingtalk.com` 或 QQ 邮箱/坚果云/iCloud）**，同步至 **小米系统自带日历** 并经 Zepp App 自动镜像至 **T-Rex 3 手表日程与练前 30 分钟提醒**。
4. **低成本且绝不锁死单一工具**：复用用户现有的 **Google 账号 Antigravity (`agy`) 会员**实现 **¥0 额外大模型 API 费用**，同时通过开放标准（MCP + `SKILL.md` + 本地文件层记忆 + CLI 适配器）确保未来可随时改一行配置无缝切换 `gemini-cli`、`claude`、`codex`、`opencode` 或任意 API Key，零失忆、零重写。

---

## 二、 目标、非目标与反目标（Goals / Non-Goals / Anti-Goals）

### Goals（必须达成）
1. **两端彻底解耦（Ubuntu 本机多 CLI 复用 + 仓库可移植）**：
   * **能力与知识端（End 1）**：原封不动复用 `ZeppBridge v3.4.1+`（`zeppbridge-cli` + `zeppbridge-mcp`）与标准 `caldav-mcp`（均运行于 Ubuntu 本机 `stdio`），基于官方 `zepp-coach` 派生扩展 `bodypilot-coach/SKILL.md`，并将长期记忆、档案、体测、复盘与数据全部落盘为本地开放文件/SQLite。Ubuntu 上任意兼容 MCP + Skills 的 CLI（或从 Mac SSH 连上 Ubuntu）均可直接复用（无需为 Mac 建设远程跨机 MCP 挂载通道）。
   * **自动化与交互端（End 2）**：部署于家庭 Ubuntu 服务器的轻量单进程 Python 服务（`dingtalk-stream` + `APScheduler`），整合增量同步防抖传感器、可插拔 CLI 引擎适配器、确定性发布与实时课表查询层、钉钉流式 AI 卡片与互动按钮回调处理器（**彻底省去前端 Web/PWA 开发与维护**）。
2. **精准适配“力量 + 有氧 + 少量骑行”真实场景**：
   * 同步管道自动排空 `workout-details` 队列，拿到 T-Rex 3 力量逐组明细、骑行、HRV 与 Readiness；
   * 练后 **20 分钟静默合并窗口**自动将“50 分钟力量 + 25 分钟跑步机”合并为单次综合训练课统一复盘；
   * 晨间报告门控确保 `sleep` 与 `readiness/hrv` 数据齐全后再推送。
3. **双日历公网可达、无重复、无阻断同步**：
   * 跑步/骑行下发 T-Rex 3 训练日历（严格遵守标题 `<= 14` 字符及 7 天空窗防清空占位规则）；
   * 全量课表（力量 + 有氧 + 骑行）写入 **公网 CalDAV（首选钉钉日历 CalDAV `calendar.dingtalk.com`，兼容 QQ 邮箱/坚果云/iCloud）**，借助确定性日程标记 `[ZC-PLAN:YYYY-MM-DD-N]` 实现增删改零残留重复，同步至小米系统日历并镜像至 T-Rex 3 手表日程，附带练前 30 分钟 `VALARM` 提醒触发手表通知镜像。
4. **硬性隔离的人机审批边界**：
   * 用户在钉钉单聊中主动下达的“推迟/加练/换课”在校验日程冲突后直接落地同步手表与日历；
   * 后台练完自动触发的微调提案**绝不静默覆盖手表与日历**——运行期通过隔离会话 + 工具权限拒绝（`deny`）双重阻断写发布，仅落盘待确认草稿并推送带操作按钮的钉钉互动卡片，由用户在卡片点击 **`[✅ 确认同步手表与日历]`**（或回复确认）后才执行发布。
5. **省心无人值守的家庭服务器交付物**：包含针对 **华硕飞行堡垒 FX502VM** 的 Ubuntu 24.04 低功耗改造脚本、`systemd --user` 断电重启自动恢复方案（无需人工解锁密钥环）、以及 `apptoken` 过期退出码 `3` 钉钉告警 + 按需轻量 WebVNC 30 秒重登流程。
6. **设备三端解耦（个人终端 / 手表 / 智能体重秤）与冷启动体测建档**：
   * 每个用户（`users/<user_id>/profile.yaml`）将硬件抽象为 **3 个完全独立的可插拔维度**：**个人终端（`terminal`：钉钉成员 ID / CalDAV 日历）**、**手表（`watch`：运动/睡眠/HRV/课表下发）**、**智能体重秤（`scale`：身高体重与体成分追踪）**；
   * **多用户天然免口令隔离**：一期仅落盘 `users/me/`（绑定你的钉钉 `senderStaffId` + T-Rex 3 + Zepp/截图体测）；二期新增家庭成员（如 **iPhone + Apple Watch**）只需将其拉入同一个钉钉免费空团队、新建 `users/<partner>/profile.yaml` 并按需插入 `AppleWatchProvider`（接收 `Health Auto Export` JSON + iPhone 原生 CalDAV/可选 Watchletic）或 `MijiaScaleProvider`（适配小米体脂秤 S400），核心引擎、防抖器与钉钉入口零重构复用；
   * 补齐**首次冷启动建档初始化（Onboarding）**：首次发消息自动预填穿戴/秤源已有的身高、体重、体脂与 28 天心率基线，通过一轮简短对话补齐目标、器械、伤病与摸底重量；日常支持自动体脂秤同步、聊天口头报体重及**在钉钉发送体脂秤 App 截图 / 健身房 InBody 照片由多模态模型自动提取入库**。

### Non-Goals（一期明确不做）
* 不在 GTX 1060 独显上部署本地大语言模型推理。
* 不开发自定义 Web 前端 / PWA 页面，不自建 `Radicale` CalDAV，不引入 Server酱³ / `ntfy` 等第三方推送平台，不依赖公网 IP 或域名备案。
* 手机端日常使用不依赖 Tailscale（Tailscale 仅用于服务器运维 SSH / 按需 WebVNC 续期 `ZeppBridge`）。
* 不支持 Mac 桌面端跨网络远程实时挂载 Ubuntu 的 `zepp.db` 或 MCP（Mac 仅用于前期开发测试与按需 SSH）。
* 不修改或自行编译 `ZeppBridge` 的 Rust 源码（直接消费官方 `v3.4.1+` 发布二进制）。
* 一期不开发自定义 Zepp OS 手表小程序；一期不编写 Apple Watch（Health Auto Export / Watchletic）与独立米家体脂秤（S400 / BLE）的具体对接代码（仅完成三端抽象接口与目录预留）。

### Anti-Goals（哪怕跑通也算失败的红线）
* **拆单打断**：用户刚做完力量训练、正在跑步机上有氧时提前误发“漏练有氧”复盘并篡改课表。
* **后台静默覆盖手表**：后台自动复盘因上下文污染或模型幻觉，未经用户确认就直接改写 T-Rex 3 未来 7 天课表。
* **换 CLI 即失忆**：把运动员伤病、动作目标配重、当前排期锁死在某个 CLI 私有会话库里，换 CLI 后全部丢失。
* **日历雪崩重复**：每次推迟或改期都在手机日历新增重复日程而未清理旧日程。
* **依赖手机挂 VPN 才能用**：小米手机临时切换或关闭 VPN 时收不到复盘卡片、聊不了天或日历不同步。
* **静默断更**：`ZeppBridge` 高级通道 `apptoken` 数月后自然过期却无感知，导致 HRV/力量/骑行长期停止同步。

---

## 三、 硬性约束与已验证底层契约（Constraints）

### 1. 穿戴硬件与钉钉免费空团队终端契约
* **物理同步路径**：T-Rex 3 的 Wi-Fi 日常休眠省电，上行数据上传与下行课表同步均走：`T-Rex 3 <--蓝牙 BLE--> 小米手机 Zepp App <--HTTPS--> Zepp 云端 <--> Ubuntu 服务器`。小米手机端需对 **Zepp App**（以及若使用 `DAVx⁵` 增强后台日历同步时对 `DAVx⁵`）开启「多任务锁后台 + 电池优化无限制 + 自启动」。
* **钉钉免费空团队 Stream 机器人契约（已核查官方开放平台规则）**：
  * 未认证个人免费企业组织可直接创建**企业内部应用**，添加**机器人能力**并选择 **Stream 模式**（服务器主动出站 WebSocket 长连接，免公网 IP、免回调域名）；
  * 必开应用权限：机器人收发单聊消息权限、**`Card.Instance.Write`**（互动卡片创建/更新）、**`Card.Streaming.Write`**（AI 卡片流式打字机更新）；每次修改权限或卡片模板后必须在钉钉开发者后台**重新发布应用版本**，并将可见范围设为团队成员；
  * 互动卡片按钮点击事件同样经由 **Stream 长连接**直接回调本地 Python 服务；钉钉在小米走官方 MiPush、在 iPhone 走官方 APNs，免后台保活秒推；
  * **钉钉日历 CalDAV 同步**：在钉钉日历设置中生成专属 CalDAV 凭证（服务器地址 `calendar.dingtalk.com` + 用户名 + 专用密码），在小米自带日历「设置 → 日程导入 → CalDAV 账户导入」填入（若 HyperOS 后台拉取偏慢，可配 `DAVx⁵` 接管同步写入系统日历；且 `calendar.py` 兼容任意标准 CalDAV，随时可在 `profile.yaml` 切到 QQ 邮箱/坚果云/iCloud）。

### 2. `ZeppBridge v3.4.1+` 双通道与无头契约
* **强制版本 `>= v3.4.1`**：`v3.4.0` 彻底修复了手表力量单组重量异常/放大 10 倍 Bug（Issue #170）并新增 `get_strength_progress`；`v3.4.1` 新增心率区间课表自动换算与 `import-xunji`。
* **双通道分工**：
  * **官方通道 (`official`, `api-open.zepp.com`)**：唯一支持 `publish_training_plan` 推表通道（仅支持 `RUNNING`、`CYCLING`、`POOL_SWIMMING`、`OPEN_WATER_SWIMMING` 四类；7 天执行窗 / 56 天排期上限；名称 `<= 14` 字符），且提供睡眠 REM 真值与小睡；支持经 `zeppbridge.com` 自动刷新 OAuth。
  * **高级通道 (`advanced`)**：提供力量训练明细、骑行、夜间 HRV、Readiness、压力、血氧、VO₂max 与 11 项体成分。要求 Zepp App 账号已绑定手机号/邮箱+密码；其 `apptoken` 数周至数月会自然过期，无头无法自动续期，必须监控退出码 `3` 钉钉告警并通过按需 WebVNC 30 秒刷新。
* **无头凭证与初始化契约**：
  * 严禁在格式化前的 Win10 上尝试导出 `credentials.json`（Win10 存系统凭据管理器）。必须在 Ubuntu 上以环境变量 `ZEPPBRIDGE_CREDENTIAL_STORE=file` 与 `ZEPPBRIDGE_DATA_DIR=/srv/bodypilot/users/me/zepp-data`（权限 `0700`）登录一次双通道，生成 `0600` 权限的 `credentials.json`，并开启 `aiMayPublish`。
  * 首次无头初始化须执行：`zeppbridge-cli zones --set hr_reserve --max-basis observed_max --resting-basis device_resting`。
* **无头 CLI 退出码与队列契约**：
  * `sync --mode incremental --json` 仅拉摘要并入队详情；必须紧接着执行 `workout-details --channel advanced --max-items 20 --json`（有新跑步时补跑 `--channel official`）排空队列。
  * 退出码契约：`0` 正常；**`8` 表示详情队列仍有剩余项或退避项（绝非崩溃错误，需循环拉取或留待下轮）**；`4` 表示跨进程写锁被 MCP 占用（优雅跳过本轮）；`3` 表示凭证/Token 失效（触发防重告警）。
* **计划发布 7 天空窗保护锁**：无头 `publish_training_plan` 硬编码 `confirm_clear = false`。当未来 7 天内可推表运动为 0 条时会报错 `err.training_plan.needs_clear_confirmation`（`WALKING` 为 `local_only` 无法绕过）。规则层必须在 7 天窗口无跑/骑排期时，自动保留一条 `RUNNING` 类型 **`15m 恢复跑[可跳过]`**（12 字符，严格满足 `<= 14` 字符）占位。
* **无头写库工具**：`v3.4.1+` 中 `draft_training_plan` 原生接受 `strength` 作 `local_only` 写入统一周历；`propose_coach_note`、`save_injury`、`save_race`、`save_life_event`、`save_shoe`、`annotate_workout` 均即时生效并记录于 `mcp_writes` 撤销账本。

### 3. Antigravity CLI (`agy`) 与跨 CLI 兼容性契约
* **主大脑 `agy` CLI**：Linux 单二进制安装（`curl -fsSL https://antigravity.google/cli/install.sh | bash`），支持 `agy login --no-browser` 完成个人 Google 账号 `agy` 会员登录，并通过 `agy login --status` 检测登录状态；**禁止**任何第三方脚本窃取 OAuth 凭证。
* **已核实模型标识与会话参数**：
  * 模型标识：`gemini-4-hydrogen-medium`（快速档）、`gemini-4-carbon-high`（深度档）；
  * 无头调用：`agy -p "<prompt>" [--conversation <id>] --model <model> --output-format stream-json`；
  * 单次会话权限覆盖：`agy` 原生支持 `--settings` 参数（仅对本次运行生效、不落盘），权限优先级 `Deny > Ask > Allow`，可用于在后台巡检时硬性拒绝发布类工具。
* **跨 CLI 命名避坑**：MCP Server 别名**严禁包含下划线 `_`**（统一使用 `zeppbridge`、`caldav-mcp`），确保日后切换到 `@google/gemini-cli` 时策略引擎解析不失效。
* **公网代理分流**：Ubuntu 调用 Google/Antigravity 服务需海外出站代理（`HTTPS_PROXY`），同时配置 `NO_PROXY="localhost,127.0.0.1,100.64.0.0/10,.ts.net,.dingtalk.com,.alicdn.com,.zepp.com,.huami.com,.qq.com,.jianguoyun.com,.163.com"` 确保钉钉 Stream 长连接、华米与 CalDAV 直连国内。

### 4. `langmail/caldav-mcp` 契约
* 使用 `langmail/caldav-mcp`（需 Node.js `>= 22.20`）连接钉钉/公网 CalDAV；
* `create_event` / `update_event` 使用 **`alarms`** 参数写入 `-PT30M` 提前 30 分钟 `VALARM` 提醒（`reminderAt` 仅用于 `create_todo`）；因服务端自动生成 `uid`，确定性匹配标记 `[ZC-PLAN:YYYY-MM-DD-N]` 写入 `DESCRIPTION` 中供先查后改，支持同一天安排多节训练。

---

## 四、 方案对比与选型结论（Approaches）

| 方案路线 | 核心构成 | 关键权衡（Trade-offs） | 结论 |
| :--- | :--- | :--- | :--- |
| **路线 1：通用机器人面板（`AstrBot` / `OpenClaw`）** | 通用多平台面板 + `mcporter` 桥接 + 外部脚本 | `OpenClaw` 需 `mcporter` 且默认心跳高耗 Token；`AstrBot` 较难做精确防抖、跨端硬隔离拒绝推表与复用 `agy` 会员 | ❌ 放弃 |
| **路线 2：自建手机 Web PWA + Tailscale + Server酱³** | FastAPI 网页 + 按需开 Tailscale + 第三方 MiPush | 需维护前端页面与口令 Cookie，出门聊个天或点确认前还得手动切开 Tailscale | ❌ 放弃（用户拍板换钉钉空团队） |
| **路线 3：`OpenCode v2` / `Hermes Agent` + API Key** | 现成开源网关 + 付费 API Key | 依赖 API Key，无法合法复用用户现有 Google 账号 `agy` 会员额度 | ⚠️ 保留为热切换备选引擎（`CLI_BACKEND=opencode`） |
| **路线 4（最终选定）：钉钉免费空团队 Stream 机器人 + 可插拔本地 CLI 适配器（默认 `agy`）+ 极薄 Python 守护 + 双标准 MCP** | `dingtalk-stream` 长连接 + AI 流式互动卡片 + 本地 `agy` CLI（默认）+ `ZeppBridge v3.4.1+` + CalDAV | 手机只需装钉钉，**免 Tailscale、免前端、免公网 IP、免第三方推送、¥0 模型费、改一行 `.env` 随时换任意 CLI 零失忆**，且二期拉家人进空团队即天然多用户隔离 | ✅ **最终选定** |

---

## 五、 详细系统架构与模块设计

### 1. 整体拓扑与目录契约（`/srv/bodypilot/`）

```mermaid
flowchart TB
    subgraph UserDevices["用户侧三端设备 (按人独立插拔 · 手机免装 VPN)"]
        Terminal["① 个人终端：钉钉免费空团队单聊机器人 (AI卡片/按钮/发图) + 手机系统日历"]
        Watch["② 手表端 (一期: Amazfit T-Rex 3 / 二期: Apple Watch)"]
        Scale["③ 智能体重秤端 (一期: Zepp体测+钉钉发图识图 / 二期: 米家S400或Apple Health)"]
    end

    subgraph Cloud["公网中继层 (免家里公网 IP · 手机 5G 随时可达)"]
        DingCloud["钉钉开放平台 (Stream 长连接 + AI 互动卡片 + 原生 MiPush/APNs)"]
        ZeppCloud["Zepp 云端 (官方开放 + 高级私有通道)"]
        PubCal["标准 CalDAV 日历 (钉钉日历 calendar.dingtalk.com / QQ邮箱 / iCloud)"]
    end

    subgraph Server["家庭 Ubuntu 24.04 服务器 (华硕 FX502VM · 10~14W · /srv/bodypilot)"]
        subgraph End1["第一端：Ubuntu 本机跨 CLI 通用能力与记忆层"]
            ZeppMCP["ZeppBridge v3.4.1+ (cli + stdio mcp + zepp.db)"]
            CalMCP["langmail/caldav-mcp (stdio mcp)"]
            Skill["bodypilot-coach/SKILL.md + AGENTS.md"]
            Mem["users/<id>/memory (档案/配重/体测CSV) & reports"]
        end

        subgraph End2["第二端：极薄 Python 调度、三端 Provider 与钉钉 Stream 壳"]
            DingBot["terminal/dingtalk.py (Stream 收发消息/图片 + 流式卡片 + 按钮回调)"]
            Watcher["APScheduler (10m 三步同步 + 20m 合并防抖 + 退出码守卫)"]
            Adapter["CLIBackend 适配器 (默认 agy; 热切 gemini/claude/opencode/custom)"]
            Actions["actions.py (确定性一键发布 + 实时课表与体测卡片查询)"]
        end
    end

    Watch <-->|"BLE / 手机中转"| ZeppCloud
    Scale -.->|"自动同步 / 截图发图"| ZeppCloud
    Scale -.->|"或截图发进钉钉单聊"| DingCloud
    ZeppCloud <-->|"同步 / 推表"| ZeppMCP
    Terminal <-->|"5G 聊天 / 卡片按钮 / 原生推送"| DingCloud
    Terminal <-->|"5G 公网日历同步"| PubCal
    Terminal -->|"日历 & 练前30m提醒镜像"| Watch
    DingCloud <-->|"出站 WebSocket Stream"| DingBot
    Watcher -->|"sync + workout-details"| ZeppMCP
    Watcher -->|"隔离只读唤醒"| Adapter
    Watcher -->|"主动推复盘与提案卡片"| DingBot
    DingBot -->|"按 user_id 互斥锁对话"| Adapter
    DingBot -->|"卡片确认按钮 / 查课表指令"| Actions
    Actions <-->|"stdio MCP / 只读 DB"| ZeppMCP
    Actions <-->|"Python caldav"| PubCal
    Adapter <-->|"stdio MCP"| ZeppMCP
    Adapter <-->|"stdio MCP"| CalMCP
    Adapter --- Skill
    Adapter <--> Mem
    CalMCP <-->|"HTTPS"| PubCal
```

**服务器标准目录结构**（开发期在 Mac 路径 `./bodypilot` 搭建测试，部署至 Ubuntu `/srv/bodypilot` `[设计建议]`）：

```text
/srv/bodypilot/
├── .env                                 # 全局引擎切换(CLI_BACKEND=agy)、钉钉 ClientID/Secret、模型分层与代理配置
├── AGENTS.md                            # 跨 CLI 统一系统入口说明
├── GEMINI.md -> AGENTS.md               # 软链接（适配 agy / gemini-cli）
├── CLAUDE.md -> AGENTS.md               # 软链接（适配 claude-code）
├── .agents/
│   └── skills/
│       └── bodypilot-coach/
│           └── SKILL.md                 # 基于官方 zepp-coach 派生的“力量+有氧+骑行+双日历”教练技能
├── users/                               # 按人隔离目录（通过钉钉 senderStaffId 自动路由；一期仅启用 users/me/）
│   └── me/
│       ├── profile.yaml                 # 三端声明：terminal(钉钉 staffId + CalDAV配置) + watch(zepp) + scale(zepp/manual)
│       ├── zepp-data/                   # 权限 0700；含 zepp.db、auth.json、official.json、credentials.json(0600)
│       ├── memory/
│       │   ├── athlete_profile.md       # 含 YAML 头(initialized/身高/初始体重/目标/每周时段/器械/伤病)
│       │   ├── body_metrics.csv         # 统一体测时序账本：日期,来源,体重,体脂%,肌肉kg,内脏脂肪,BMR
│       │   └── strength_progression.md  # 力量动作目标配重与口头汇报兜底账本（与 get_strength_progress 互补）
│       ├── uploads/                     # 钉钉发来的临时体脂秤截图 / InBody 照片（提取完可按策略清理）
│       └── reports/
│           └── YYYY-MM-DD-{morning|workout}.md  # 每次自动复盘与早报 Markdown 归档
├── state/
│   └── bodypilot.db                      # 轻量 SQLite（所有表带 user_id 隔离）：对话索引、待确认提案、卡片 outTrackId、水位线
├── app/
│   ├── main.py                          # 单进程入口：启动 DingTalk Stream 客户端 + APScheduler + 按用户互斥锁
│   ├── config.py                        # 强类型全局与用户配置加载（Pydantic Settings）
│   ├── providers/                       # 三端可插拔适配层（一期实现钉钉终端 + zepp 手表/体测）
│   │   ├── terminal/
│   │   │   ├── base.py                  # TerminalProvider 抽象协议（收消息/流式回复/推提案卡片/收按钮回调）
│   │   │   ├── dingtalk.py              # 钉钉免费空团队 Stream 实现（单聊文字/图片下载、AI流式卡片、按钮回调）
│   │   │   └── calendar.py              # 标准 CalDAV 读写（默认钉钉 calendar.dingtalk.com，兼容 QQ邮箱/坚果云/iCloud）
│   │   ├── watch/
│   │   │   ├── base.py                  # WatchProvider 抽象协议（同步/只读状态/推表发布）
│   │   │   └── zepp.py                  # ZeppBridge v3.4.1+ 实现（CLI 同步、详情排空、stdio MCP 发布与 zepp.db 查询）
│   │   └── scale/
│   │       ├── base.py                  # ScaleProvider 抽象协议（拉取/接收体测并归一化写入 body_metrics.csv）
│   │       └── zepp_and_manual.py       # 读取 ZeppBridge 11项体成分 + 钉钉发图识图/口头录入（预留 mijia/apple）
│   ├── backends.py                      # 可插拔 CLIBackend 适配器（支持前台对话与后台拒绝发布两种运行态）
│   ├── watcher.py                       # 按用户调度：10分钟手表/体秤同步 + 20分钟力量有氧防抖合并 + 晨间门控 + 退出码守卫
│   └── actions.py                       # 确定性动作执行器（响应卡片按钮一键发布 + Python caldav 同步 + 快捷查课表/档案卡片）
└── deploy/
    ├── install_ubuntu.sh                # Ubuntu 24.04 + FX502VM 依赖、ZeppBridge、agy、keyring、低功耗调优与 linger 配置
    ├── bodypilot.service               # systemd --user 常驻守护服务（绑定用户 D-Bus 密钥环会话）
    ├── bodypilot-vnc.service                 # 按需启动的轻量 WebVNC 服务（仅绑定 Tailscale 运维网卡，供 30 秒重登 ZeppBridge）
    ├── mcp_config.example.json          # 标准 MCP 挂载模板（~/.gemini/config/mcp_config.json）
    └── agy_settings.example.json        # ~/.gemini/antigravity-cli/settings.json 最小权限白名单模板
```

> **二期三端自由组合扩展说明**：
> * **新增苹果成员（iPhone + Apple Watch）**：直接把对方拉进你的同一个钉钉免费空团队，新建 `users/<partner>/profile.yaml`（绑定对方钉钉 `senderStaffId` + 其钉钉或 iCloud CalDAV，iPhone 钉钉原生走 APNs 通知无需额外装 Bark）；在 `app/providers/watch/` 新增 `apple_watch.py`（通过本地 HTTP 接收 `Health Auto Export` JSON 复用同一套防抖器，进阶可接 `Intervals.icu` + `Watchletic`）。
> * **新增小米体脂秤 S400 / 八电极**：在 `app/providers/scale/` 下新增 `mijia_scale.py`（通过米家云拉取称重数据并按账号/体重区间分流写入对应用户的 `body_metrics.csv`），前期直接把米家 App 截图发给钉钉机器人即可多模态自动入库。

---

### 2. 第一端设计：`bodypilot-coach/SKILL.md` 与双日历协议

基于 `ZeppBridge v3.4.1+` 官方 `zepp-coach/SKILL.md` 派生，保留其全部数据严谨性规范（`null` 不得作 0、区分每日/单次 `trainingLoad`、WGS-84 坐标），新增并强化以下 6 项规则：

1. **三栖训练统筹原则（健身房力量 + 有氧 + 少量骑行）**：
   * 排课或微调前必读 `get_training_context`、`get_baselines`（28/90 天 HRV/RHR 个人常态带）、`get_strength_progress` 及当前用户的 `users/<user_id>/memory/athlete_profile.md`；
   * 负荷防冲突：避免大重量下肢力量训练后 24 小时内安排高强度间歇跑或长距离骑行；当昨晚 HRV 跌破个人常态下限或 Readiness 偏低时，主动建议力量减组/降重或将有氧降级为 Zone 1~2 轻松恢复。
2. **统一周计划写入与 7 天防清空保护**：
   * 调用 `draft_training_plan` 写入包含 `strength`（自动 `local_only`）+ `running` / `cycling` 的完整 7 天计划；
   * 推表名称硬限 **`<= 14` 字符**（如 `Z2 轻松跑 35m`、`间歇跑 4×4m`、`室内骑行 45m`）；
   * 若未来 7 天窗口内无任何 `RUNNING` / `CYCLING` 排期，自动插入一条 `RUNNING` 类型 **`15m 恢复跑[可跳过]`**（12 字符）占位以避开无头 `needs_clear_confirmation` 阻断锁。
3. **手机系统日历 + T-Rex 3 手表日程双保险规范**：
   * 操作公网 CalDAV 专属子日历「训练计划」；每条日程在 `DESCRIPTION` 首行写入确定性匹配标记 `[ZC-PLAN:YYYY-MM-DD-N]`（`N` 为当日第几节，支持一天两练），改期/推迟/删除时先按标记检索再更新或清理，杜绝残余重复日程；
   * **手表可直读的浓缩 `SUMMARY`**（控制在 28 个汉字以内，适配 T-Rex 3 表盘日历卡片）：如 `🏋️胸背: 卧推80×5×5 | 划船70×4×8 | 肩推22×4×10` 或 `🏃有氧: Z2 轻松跑 35分钟`；
   * **完整 `DESCRIPTION` 备注**：热身递进组、正式组×次数×目标重量、目标 RIR/RPE、组间休息秒数及注意事项；
   * **强制设置 `alarms` = `-PT30M`（练前 30 分钟 `VALARM` 提醒）**：触发小米日历系统提醒，并经 Zepp App 蓝牙通知镜像将完整处方推上 T-Rex 3 屏幕。
4. **双模式发布门禁（运行时硬隔离）**：
   * **后台自动触发（晨间早报 / 练后复盘）**：严禁直接调用 `publish_training_plan` 或直接写 CalDAV！仅调用 `draft_training_plan` 保存草稿，并在回复末尾输出标准结构化 `proposal` JSON 块（包含摘要 + 精确的 CalDAV 增删改清单），由外壳存入 `bodypilot.db` 的 `pending_proposals` 表并推送带确认按钮的钉钉互动卡片。
   * **用户在钉钉单聊主动指令（“今晚加班推迟到明天” / “周六加一场 30km 骑行” / “确认同步”）**：校验日程冲突后直接调用 `draft_training_plan` + `publish_training_plan` + `caldav-mcp` 完成双日历同步，并回传变更前后对照摘要。
5. **力量训练记录三态兼容**：优先读取 `get_strength_progress`（`v3.4.1+` 手表逐组重量与 1RM）；若某次记录缺少重量或用户口头在钉钉补充体感与重量，同步调用 `annotate_workout`（记 RPE/酸痛）+ `save_injury`（长期伤病）并更新 `users/<user_id>/memory/strength_progression.md`。
6. **冷启动建档（Onboarding）与体成分持续追踪**：
   * 检测到当前用户 `users/<user_id>/memory/athlete_profile.md` 处于 `initialized: false` 时，教练先自动查询手表/体秤侧已有的身高、体重、体脂与 28 天心率基线展示给用户核对，再通过 1 轮简短问答补齐**准确身高、当前体重、目标体重/体脂、训练目标（增肌/减脂/体能）、每周可练天数、器械条件、伤病史与常见力量摸底重量**，确认后写入 `athlete_profile.md`（置 `initialized: true`）与首条 `body_metrics.csv`；
   * 平时自动吸收 `ScaleProvider` 同步的最新体成分数据；用户在钉钉口头报体重或发送**体脂秤 App 截图 / 健身房 InBody 报告照片**时，直接提取体重、体脂率、肌肉量、内脏脂肪与 BMR 追加进 `body_metrics.csv`，并在周复盘中结合体成分趋势微调热量与有氧容量。

---

### 3. 第二端设计：极薄 Python 调度、可插拔 CLI 适配器、确定性执行与钉钉终端

#### A. 可插拔 `CLIBackend` 适配器与后台硬权限隔离（`app/backends.py`）`[设计建议]`
* **抽象协议**：统一异步接口 `stream_turn(prompt: str, session_id: str | None, tier: Literal["fast", "smart"], mode: Literal["interactive", "proposal_only"], attachments: list[Path] | None = None) -> AsyncIterator[BackendEvent]`。
* **后台硬隔离防串话 `[设计建议]`**：
  * 前台用户单聊使用按人持久的 `chat_session_id`（累计满 25 轮或每周一自动轮转新会话，首轮自动挂载 `athlete_profile.md` 索引）；
  * 后台 Watcher 自动复盘与早报采用 **`mode="proposal_only"` 的独立临时会话**（不继承历史 `"确认同步"` 对话，避免串话误发），同时在运行期叠加**工具拒绝护栏**：
    * 默认 `agy` 后端自动附加 `--settings '{"permissions":{"deny":["mcp(zeppbridge/publish_training_plan)","mcp(caldav-mcp/create_event)","mcp(caldav-mcp/update_event)","mcp(caldav-mcp/delete_event)"]}}'`；
    * `claude` 后端附加对应 `--disallowedTools`，`gemini`/`opencode` 后端切换只读策略/MCP 模板；
  * 后台复盘完成后，前台下一轮单聊自动附带最近一次复盘归档路径引用，确保你在钉钉里看到推送卡片后直接回复追问就能无缝接着聊。
* **模型分层与内置驱动预设（改 `.env` 中 `CLI_BACKEND` 一行即切）**：
  * `agy`（默认）：`fast` → `gemini-4-hydrogen-medium`，`smart` → `gemini-4-carbon-high`；命令 `agy -p <prompt> [--conversation <id>] --model <model> --output-format stream-json`；
  * `gemini`：`fast` → `gemini-2.5-flash`，`smart` → `gemini-2.5-pro`；
  * `claude` / `opencode` / `custom`（支持自定义命令模板）。

#### B. 确定性发布执行器与快捷查询（`app/actions.py`）`[设计建议]`
* **零 LLM 消耗一键确认发布（响应钉钉卡片按钮回调 `approve:<proposal_id>`）**：
  * 校验目标提案在 `bodypilot.db` 中仍为 `pending` 且未过期，且回调操作人 `senderStaffId` 匹配提案所属 `user_id`；
  * 通过轻量 Python `stdio` MCP 客户端调用 `zeppbridge-mcp` 的 `publish_training_plan` 将已落盘草稿同步至 Zepp 云端（T-Rex 3 运动日历）；
  * 通过 Python `caldav` 库按提案 JSON 中的精确变更清单（根据 `[ZC-PLAN:YYYY-MM-DD-N]` 查找、更新、新增或删除）幂等同步 CalDAV 日历，并附带 `-PT30M` `VALARM`；
  * 成功后立即原地更新该钉钉互动卡片状态为 **`✅ 已同步手表与手机日历`**（按钮置灰防重复点击）；点击 **`[❌ 仅保留复盘不改课表]`** 则将提案标为 `dismissed` 并原地刷新卡片状态。
* **聊天确认自动刷新旧卡片 `[设计建议]`**：若用户在钉钉里直接回复“确认同步”而非点卡片按钮，后端监听到 `stream-json` 中 `publish_training_plan` 成功事件后，自动按 `outTrackId` 更新对应待确认卡片状态并标记提案 `approved`。
* **免大模型快捷指令（零等待零配额 `[设计建议]`）**：用户在钉钉发送 **`课表`** / **`今日`** 或 **`档案`** / **`体测`** 时，`actions.py` 直接以只读方式查询 `zepp.db` + 实时 CalDAV + `body_metrics.csv`，秒回一张排版清晰的钉钉卡片展示今日力量动作处方、未来 7 天双日历状态与最新恢复/体脂指标。

#### C. 增量同步与防抖状态机（`app/watcher.py`）
每 10 分钟触发一轮（按用户 `asyncio.Lock` 保护，避免与单聊冲突）：
1. **Step 1 增量拉取**：执行 `zeppbridge-cli sync --mode incremental --json`。
   * 返回 `4`（写锁占用）→ 安全跳过等下轮；
   * 返回 `3`（`apptoken` 或 OAuth 失效）→ 主动推送钉钉高优告警卡片“⚠️ Zepp 凭证已过期，请用浏览器打开 WebVNC 30 秒重新登录”（12 小时内至多推送 1 次防轰炸）。
2. **Step 2 排空明细队列**：循环最多 3 次执行 `zeppbridge-cli workout-details --channel advanced --max-items 20 --json`（本轮有新跑步时补跑 `--channel official`），将退出码 **`0` 和 `8` 均视为正常**。
3. **Step 3 晨间健康报告门控**：
   * 只读查询 `zepp.db` 检查今日 `sleep` 是否已入库且今日未发过早报；
   * 若 `readiness` 或夜间 `hrv` 同时到位，立即以 `mode="proposal_only", tier="fast"` 唤醒生成早报并推送钉钉单聊卡片；
   * 若仅有 `sleep`，等待满 **30 分钟**（或过当日 **10:00 AM**）兜底触发并如实标注缺项。
4. **Step 4 练后 20 分钟防抖合并门控**：
   * 发现 `end_time > last_reviewed_workout_end_time` 的新运动后，检查 `now - max(end_time) >= 20 分钟`；
   * 未满 20 分钟继续等待（防“力量+跑步机”拆单打断）；满 20 分钟后将间隔 `< 45 分钟` 的连续记录合并为单次综合训练事件，以 `mode="proposal_only", tier="smart"` 唤醒生成复盘归档至 `users/<user_id>/reports/`、如有微调则写入 `pending_proposals`、更新水位线并推送带 **`[✅ 确认同步手表与日历]`** / **`[❌ 仅保留复盘不改课表]`** 按钮的钉钉互动卡片。

#### D. 钉钉免费空团队 Stream 机器人终端（`app/providers/terminal/dingtalk.py`）
* **连接方式**：官方 `dingtalk-stream` Python SDK 常驻长连接（自动断线重连），同时注册单聊消息回调处理器与互动卡片按钮回调处理器；
* **消息与多模态支持**：
  * **文字 & 语音**：直接接收文本及钉钉语音转文字消息，收到消息即投放一张 **AI 流式卡片**（`Card.Streaming.Write`）实时展示思考/工具进度与最终回复；
  * **图片（体脂秤截图 / InBody 拍照）**：自动通过钉钉机器人 `downloadCode` 接口下载原图到 `users/<user_id>/uploads/`，随 prompt 一并交由 `agy` 多模态解析并写入 `body_metrics.csv`；
  * **常用操作**：支持自然语言随口说“今晚推迟到明天 / 今天疲劳降阶 / 周末加一场骑行 / 体重 74.2kg”，或发快捷词 `课表`、`档案` 秒查实时状态。

---

## 六、 家庭服务器无人值守改造与运维方案（华硕飞行堡垒 FX502VM + Ubuntu 24.04）

1. **FX502VM 硬件实测功耗与低功耗长稳调优**：
   * **核实硬件规格**：华硕飞行堡垒 FX502VM 搭载移动版 **Intel Core i7-7700HQ（45W）+ NVIDIA GTX 1060（Pascal 架构，支持 NVIDIA Optimus 核显切换）**。
   * **功耗与电费预算（7×24 全月 720 小时）**：优化后合盖熄屏整机墙插功耗约 **10W ~ 14W**，月耗电 **7.2 ~ 10.1 度**（按 ¥0.55/度计 **约 ¥4 ~ ¥6/月**）；若未做独显休眠调优导致 GTX 1060 卡在高功耗态，会升至 30W~45W（21.6~32.4 度/月）。
   * **Pascal 独显避坑与 0W 断电**：装 Ubuntu 24.04 时**严禁安装默认 `-open` 开源内核驱动**（仅支持 Turing 16 系及以上）；直接采用 Optimus 核显模式（`prime-select intel` + PCI Runtime PM 断电独显），将 GTX 1060 彻底压至 0W 静音运行。
   * **通用服务器调优**：CPU 调速器设 `powersave`，`/etc/systemd/logind.conf` 设 `HandleLidSwitch=ignore`，GRUB 加 `consoleblank=60` 彻底关背光，优先插 RJ45 网线（用 Wi-Fi 时关 `wifi.powersave = 2` 防钉钉 Stream 长连接半夜断流）。
   * **老电池防鼓包保护**：优先尝试华硕内核模块 `asus-nb-wmi` 将充电上限锁在 **60%**（`/sys/class/power_supply/BAT0/charge_control_end_threshold`）；若该代老 BIOS 不支持限充且 64Wh 内置电池已老化，建议拆底壳拔掉电池排线纯适配器供电。
2. **省心无人值守与 30 秒凭证续期（按用户选择“偏省心”设计）**：
   * **断电重启自动恢复 `agy`**：配置 `loginctl enable-linger <user>`，将 `bodypilot.service` 部署为 **`systemd --user`** 守护进程并绑定无密码 D-Bus `gnome-keyring`（启动时运行 `agy login --status` 自检；权衡说明：本地 Google OAuth 令牌以 `0600` 权限存放在家庭内网服务器磁盘上以换取断电重启零人工干预恢复）。
   * **按需 WebVNC 续期 `ZeppBridge`**：日常维持纯 `multi-user.target` 零桌面内存占用；预装按需服务 `bodypilot-vnc.service`（`tigervnc` + `noVNC`，仅监听 Tailscale 运维地址，默认关闭）。首次初始化及每数月收到退出码 `3` 钉钉告警时，临时拉起 WebVNC 在浏览器里 30 秒登录一次 `ZeppBridge`（自动刷新 `0600` `credentials.json`），完成即停。

---

## 七、 留给实施阶段的自由度与前置验证（What's Left to the Builder）

以下细节交给后续实施计划与编码阶段决定，无需再打扰用户：
1. `bodypilot.db` 的具体 SQLite 表结构、索引与迁移逻辑。
2. 钉钉 AI 卡片 / 互动卡片模板 JSON（含流式更新占位区与确认/忽略按钮字段绑定）的具体视觉排版与降级为 Markdown 文本消息的容错逻辑。
3. `app/backends.py` 中解析各 CLI `stream-json` 事件流的具体实现、图片附件传参适配、超时控制与重试策略。
4. 单元测试与离线集成测试套件（Mock `zeppbridge-cli` 退出码 `0/3/4/8`、Mock `agy` 流式输出、Mock 钉钉 Stream 回调与卡片按钮幂等防重、Mock 20 分钟合并防抖时间推进及 CalDAV 幂等增删改验证）。
5. **编码前的小步实测验证项（Builder Pre-Flight Checks）**：
   * 在本地已安装的 `agy` 二进制上实测一次 `agy -p --settings '{"permissions":{"deny":[...]}}'` 拦截 MCP 工具行为，以及同一会话跨轮切换 `--model` 的支持情况；
   * 下载 `ZeppBridge v3.4.1+` 后核查 `zeppbridge-mcp` 中 `draft_training_plan` / `publish_training_plan` 的精确入参 Schema 与 `zepp.db` 表结构，再锁定 `watcher.py` 与 `actions.py` 的字段映射；
   * 验证用户免费空团队钉钉应用下 `Card.Instance.Write`、`Card.Streaming.Write` 与 `calendar.dingtalk.com` CalDAV 连通性。
