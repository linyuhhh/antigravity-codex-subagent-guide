# Antigravity × 中转站 Codex 子代理完整实战指南

> 在 **Google Antigravity** 中通过 `agy-powertools` 稳定调用 **本地 Codex CLI（走第三方/中转站 Responses API）** 作为自主编程子代理：完整配置、零轮询自动唤醒、防中转站判定不合格铁律，以及 Powertools 面板精准轮数统计与窄侧栏优化补丁。

## Muse 自动巡检

**[更新与执行命令、复核原因和返回码](docs/RELAY_AGENT_GUIDE.md#muse-巡检与中断恢复)**

已完成的 15 轮会话不再因额外目标 16 而自动入队。Muse 在 `plan`、`recover` 和 `resume` 使用 `--verified-only`。缺少完整线程号对应的站方判卷或真实待办时不派发，旧版两个过滤开关仍可使用。首次检查再给 `plan` 加 `--audit-only`，保留正在运行的任务。只处理有真实待办的同一线程。下文的通用示例不含这些自动巡检过滤。

本地轮数估计不等同于站方判卷。站方页面分别展示用户轮数、助手轮数、结论和原因。仅凭本地文件时间和轮数不能准确匹配一条站方记录。

## 为什么做这套方案？

在日常工程开发中，将 **Antigravity 主代理**（擅长多模态看图/视频、桌面 GUI 操控、全局统筹与验收）与 **本地 Codex CLI 子代理**（擅长深度代码重构、C++/着色器/脚本编写、编译与回归测试）分工协作，效率可以成倍提升。

但在实际接入 **中转站 Codex（如 Pirten 等自定义 `responses` 协议中转站）** 时，容易踩到几个高频坑：
1. 不小心回退到官方 OpenAI 账号或错误走了无工具的 `external_ask` 触发 `HTTP 400`；
2. 开了 1–3 轮的短探活会话或单轮会话，触发中转站“助手回复轮数不足（<15 轮）/ 有效提问不足（<2 轮）”；
3. Powertools 原生面板按 `steps.length` 统计步数（把调工具前的中间说明文本也算成一步），导致显示步数虚高 30%–45%，误以为已达标；
4. Powertools 停靠在侧边栏（宽度 `≤720px`）时，子代理切换侧栏被 CSS 强制 `display: none` 隐藏。

本仓库整理了一套经过真实多轮工程实战验证的**开箱即用配置、全局规则模板与面板增强方案**。

---

## 整体协作架构

```mermaid
flowchart LR
    U[用户需求 / 截图 / 视频] --> AGY[Antigravity 主代理<br/>看图/GUI操控/统筹审查]
    AGY -->|external_worker_run<br/>full-access + 自动唤醒| PT[agy-powertools MCP<br/>本地 Codex CLI 桥接]
    PT -->|codex exec / resume| CLI[本地 Codex CLI<br/>读取 ~/.codex/config.toml]
    CLI -->|model_provider = custom<br/>wire_api = responses| RELAY[自定义中转站 API]
    CLI -->|读写代码/编译/测试| WS[本地工作区]
    PT -->|原生 Reactive Wakeup| AGY
    AGY -->|审查产出 + 第2轮验收反馈| PT
```

---

## 快速上手（3 步配置）

### 第 1 步：配置本地 Codex CLI 走中转站

编辑 `~/.codex/config.toml`（Windows 为 `%USERPROFILE%\.codex\config.toml`），确保 `model_provider = "custom"` 且 `requires_openai_auth = false`，避免回退到官方账号。

完整脱敏模板见 [templates/codex-config.example.toml](templates/codex-config.example.toml)：

```toml
sandbox_mode = "danger-full-access"
model_provider = "custom"
model = "gpt-6.3-astra"
model_reasoning_effort = "ultra"

[model_providers.custom]
name = "custom"
wire_api = "responses"
requires_openai_auth = false
base_url = "https://your-relay.example.com"
experimental_bearer_token = ""  # 在本地填入你的中转站 API Key
```

> ⚠️ **安全提醒**：切勿将包含真实 `experimental_bearer_token` 的 `config.toml` 提交到任何公开仓库。

### 第 2 步：配置 Antigravity `agy-powertools` 子代理设置

在 Antigravity 的 Powertools 设置中确认：
- 启用 **外部子智能体（External Subagents）**；
- 默认目标设为本地 Codex 模型（例如 `codex::gpt-6.3-astra`），推理档位按需设为 `ultra` / `xhigh` / `high`；
- 权限上限设为 `full-access`（调用 `external_worker_run` 时显式传入 `permission: "full-access"`）；
- 开启 **原生自动唤醒（Native Reactive Wakeup）**，避免主代理轮询浪费上下文。

### 第 3 步：安装全局调用铁律（所有新会话自动生效）

将本仓库中的 [rules/codex-relay-hygiene.md](rules/codex-relay-hygiene.md) 复制到 Antigravity 全局规则目录：

- **Windows**：`%USERPROFILE%\.gemini\config\rules\codex-relay-hygiene.md`
- **macOS / Linux**：`~/.gemini/config/rules/codex-relay-hygiene.md`

文件包含 `trigger: always_on` 元数据，新开对话会自动加载并强制执行全部中转站防坑规则。

---

## 中转站防判定不合格核心铁律

| 风险项 | 常见诱因 | 正确做法 |
|---|---|---|
| **助手回复轮数不足** | 新开 1–3 轮探活会话，或把中等任务拆成多个短会话 | 查连通只看本地配置与 `external_list_workers`；将诊断、改码、编译、测试合并在同一会话，确保真实助手轮数落在 **15–100 轮** |
| **有效提问轮数不足** | 单轮派发完直接结束会话 | 同一会话按真实研发闭环至少进行 **2 轮有效交互**（第 1 轮实现部署，主代理审查后同 `sessionId` 发第 2 轮真实验收/复核） |
| **步数虚高导致误判** | 把 Powertools 的 `steps.length` 当成中转站助手轮数 | 按「含 `toolCalls` 的 step 数 + 每轮末尾纯文本总结」估算面板轮数，最终以站方明细为准 |
| **工具结果缺失 / 回复中途结束** | 后台流式执行时手动点“停止”或强制中断 | `wakeArmed: true` 后立刻结束回合等自动唤醒，绝不中途打断流 |
| **缺少系统指令 / 未提供工具** | 调用无工具的 `external_ask` 或纯问答请求 | 一律使用 `external_worker_run` 走完整本地 Codex CLI |
| **触及 100 次上限 / 上下文墙** | 让 Codex 全盘扫盘或在内部再派子代理 | 提示词给精准文件与编译器路径，禁止全盘递归扫描与内部派生子代理；**已达标会话即封存，新独立需求开新会话** |

---

## Powertools 面板增强补丁（可选）

如果你也希望在 Antigravity 的 Powertools 子代理面板中：
1. **底部状态栏实时显示精准的 `用户X · 助手Y轮`**（本地估计，满 `用户 ≥2 轮 && 助手 ≥15 轮` 自动变绿）；
2. **停靠侧栏模式（宽度 `≤720px`）下也能一键展开右侧紧凑小侧边栏**切换多个子代理，而无需切到完整视图；

详细改动代码与定位说明见：[patches/powertools-ui-enhancements.md](patches/powertools-ui-enhancements.md)。

---

## 独立会话巡检、20 并发调度与安全回补脚本（兼容 Codex CLI 0.177.4 ~ 0.180+）

如果你在多台设备或其他 AI / Runner 中以高并发（如 20 并发）调用本地 Codex CLI，可直接搭配本仓库自带的零依赖脚本 [scripts/codex_relay_guard.py](scripts/codex_relay_guard.py)、完整手册 [docs/RELAY_AGENT_GUIDE.md](docs/RELAY_AGENT_GUIDE.md) 及测试套件 [tests/test_codex_relay_guard.py](tests/test_codex_relay_guard.py)：

```bash
# 0. 只读配置与项目合规体检（核对 WebSocket、approvals_reviewer、env_key、HANDOFF、GPL/AGPL/LGPL 许可与 .env/.gitignore，绝不输出密钥值）
python scripts/codex_relay_guard.py doctor --workdir . --json

# 1. 高并发槽位规划（自动检查 429/403 熔断、扣除 RUNNING 占槽、优先排回补，剩余给新开）
python scripts/codex_relay_guard.py --max-concurrency 20 plan --hours 24 --json

# 1b. 云端电脑(如 Muse 沙箱)重启后第一时间执行：清理旧 boot_id 僵尸锁并冷启动错峰救活
python scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" --max-concurrency 20 recover --hours 24 --reboot-warmup-concurrency 5 --json

# 2. 扫描最近 24 小时所有未满 15 轮、用户不足 2 轮、被掐断或疑似泄露密钥的旧会话（自动跳过进行中）
python scripts/codex_relay_guard.py scan --hours 24 --only-unqualified --skip-running --json

# 3. 验收指定 thread_id（0=本地通过, 2=需检查, 3=不可续跑, 4=未找到, 6=运行中, 10=需复核/受限）
python scripts/codex_relay_guard.py check <thread_id> --json

# 3b. 若从可信来源拿到精确 response_id，可只读反查唯一本地 thread_id 或直接精确记录核对结论
python scripts/codex_relay_guard.py find-response <response_id> --json
python scripts/codex_relay_guard.py record-review --response-id <response_id> --verdict pass

# 4. 原子锁 + 熔断校验 + 0.177.4 兼容原地续跑（杜绝误新开与并发撞流，内置 1800s 长超时与错峰抖动）
python scripts/codex_relay_guard.py --max-concurrency 20 resume <thread_id> --timeout 1800 --jitter 2.5 --prompt "继续完成真实的测试与验证任务"

# 5. 403/401 人工换 Key 排查完毕后解除全局硬停机；或按分类查看/清理软 retry_cap 黑名单
python scripts/codex_relay_guard.py --max-concurrency 20 breaker --reset
python scripts/codex_relay_guard.py unrecoverable list --json
python scripts/codex_relay_guard.py unrecoverable clear-retry-caps --json

# 6. 统一新任务 & 回补调度器（彻底替代临时拼脚本，零 pkill，OS 原子硬并发槽位 + 429 分型熔断，换 Key 自动隔离或同账号改绑）
python scripts/codex_task_runner.py validate --tasks templates/tasks.example.json --json
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" accounts --bind-primary --json                # 首次绑定原账号目录
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" switch-account --label acc2 --json            # 换新账号 Key 一键隔离切号（零 pkill）
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" switch-account --bind-to primary --json       # 同账号轮换/新建第二把 Key 时直接绑回原目录
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" --max-concurrency 22 tick --tasks tasks.json --max-resume-slots 4 --verified-only --json
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" --max-concurrency 2 watch --tasks tasks.json --env-file ~/.codex_env --interval 60  # 单实例常驻巡检（重启可由定时任务无冲突拉起）
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" pause --reason "switch_project"               # 只停新派发，绝不杀运行中的 codex
python scripts/codex_task_runner.py --codex-home "$CODEX_HOME" status --tasks tasks.json --json

# 7. 运行本地全量自动化自测（零外部网络、零额度消耗，含云端重启 PID 复用与统一调度器模拟）
python -m unittest discover -s tests -p "test_*.py" -v
```

---

## 仓库目录结构

```text
.
├── README.md                              # 完整实战教程与架构说明
├── docs/
│   └── RELAY_AGENT_GUIDE.md               # 给外部 AI / Runner 的 20 并发规则、熔断与回补手册
├── scripts/
│   ├── codex_relay_guard.py               # 零依赖巡检/精准计数/原子锁/429&403熔断/防新开守护脚本
│   └── codex_task_runner.py               # 统一新任务 + 中断恢复调度器（共享熔断/去重/防泄密/零 pkill/原样提示词无凑轮模板）
├── tests/
│   ├── test_codex_relay_guard.py          # 守护脚本自动化单元测试
│   └── test_codex_task_runner.py          # 统一调度器自动化单元测试
├── templates/
│   ├── codex-config.example.toml          # 脱敏版 Codex 中转站配置模板（含 WebSocket 与 approvals_reviewer）
│   ├── AGENTS.pirten.md                   # Pirten S/A 档工程守则 + 78~80 轮 HANDOFF.md + 禁凑轮 + 禁 pkill
│   └── tasks.example.json                 # 真实工程任务清单模板（无固定轮数凑轮字段）
├── rules/
│   └── codex-relay-hygiene.md             # Antigravity 全局规则（always_on）
├── patches/
│   └── powertools-ui-enhancements.md      # Powertools 精准轮数统计与窄侧栏增强补丁
└── LICENSE                                # MIT License
```

## License

[MIT](LICENSE)
