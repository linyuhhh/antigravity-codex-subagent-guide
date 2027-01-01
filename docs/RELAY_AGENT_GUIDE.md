# 给外部 AI / Runner 的中转站 Codex 高并发调用与回补操作手册（兼容 Codex CLI 0.177.4 ~ 0.180+）

> 将本手册与 `scripts/codex_relay_guard.py` 一起交给你的 AI / Runner，可完整覆盖 **1–20 并发** 下的六大核心风控：本地轮数估计、进行中会话隔离、回补抢槽与原子锁、被掐断会话恢复、**429 全局限流降速**、**403/401 全局硬熔断**，以及防密钥泄露。

---

## Muse 巡检与中断恢复

已启动的任务继续运行。更新调度器时只替换原有巡检命令，保留原有的 8 分钟周期和工作目录，禁止再建一个并行的定时器。丢弃旧的待启动队列。脚本不会自行安装定时器，也不会在 `plan` 或 `recover` 时启动 Codex。

### 首次更新和核对

在仓库根目录执行。必须使用原本持久化的 `CODEX_HOME`。在其他目录运行可能得到空报告。以下命令只检查队列，未运行任何回补。

```bash
git pull --ff-only origin main &&
git rev-parse --short HEAD &&
python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?需指向原有的持久化目录}" --min-assistant-rounds 15 --max-concurrency 20 plan --hours 24 --verified-only --max-resume-slots 4 --audit-only --json
```

### 核对中断记录与副本差异

用同一组记录比较窗口内判定和合并后判定。仅检查，跳过解析缓存，自动输出脱敏 JSON，实际派发量固定为 0。请使用原持久化目录。此命令不调用模型、不修改会话内容、不读取站方账号。

```bash
python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?}" --max-concurrency 20 plan --hours 24 --verified-only --max-resume-slots 4 --audit-summary
```

1. `scan`、`plan`、`recover` 用时间窗口选出相关线程，再合并相同完整 ID 的历史 rollout 副本，与 `check` 和 `resume` 使用一致的副本范围。没有近期记录的旧线程不会因此加入。使用标准 `rollout-*.jsonl` 文件，保留原生完整 ID。不要使用线程前缀执行命令。
2. `outside_window_copies` 统计多读了多少份历史文件。`window_tail_counts` 只统计窗口内记录，`tail_counts` 统计合并后的结果。`copy_changes` 仅列出两种范围中状态、末事件、工具缺失或末轮闭合等证据变化的记录。比较基于本次文件集合，不能还原以前某个时刻的快照。
3. `closed_copy_count` 统计同一线程已有本地 `OK` 且最新短副本以助手答复和 `task_complete` 正常结束、没有错误或未返回工具的情况。保留已达标副本的本地轮数，不把各副本相加。单独的短会话不会因此变成 `OK`。如果最新写入时间相同且存在未解决异常，优先复核异常。`copy_conflict_counts` 对仍需复核的冲突按中止、限流、未闭合等原因分组。`copy_changes` 只比较时间窗口范围，同一窗口内也可能存在冲突。上述字段均不代表站方判卷。
4. `tail_report` 的 `last` 是已知末事件名，`open` 表示末轮是否未闭合，`missing` 为未匹配的工具结果数，`copies` 为副本数量。如果 `copy_changes` 为空，本次汇总未发现由扩大时间范围引起的判定变化。不要据此猜测此前判卷，也不要批量重放工具操作。

`tail_counts` 按末轮证据分组。`tail_report` 列出中断和单独复核的候选，不含工作目录、消息或原始报错。`thread` 仅供人工对照，不能把前缀交给 `resume`。`kind` 说明发生了什么，`hold` 说明为什么本轮没有派发。同一条可以同时出现工具结果缺失和轮数达标，缺失工具会优先显示。

| kind | 核对方法 |
|---|---|
| `empty_failed_attempt` | 最后一次任务报错且没有观察到模型输出和有效用量事件。核对前一轮，避免把一次空重试当成原任务断流。 |
| `completion_error` / `error_event` | 末轮结束时带错误，或出现单独错误事件。`error` 为分类标签。授权、环境、取消和不明确的错误只复核。 |
| `open_turn` / `open_after_message` | 末轮未闭合。有助手消息时先复核是否已经交付。末尾的 `token_count` 仅记录用量。 |
| `missing_tool_output` | 未找到工具调用对应的输出。先确认原操作是否已生效，禁止重复执行有副作用的操作。 |
| `incomplete_reply` | 缺少可靠的结束答复。核对最后一项有效动作和任务产出。 |

`empty_failures` 是累计空失败次数，`usage_events` 是末轮用量事件数，不能直接换算为站方轮数。`REVIEW_REQUIRED` 单独计数，不进入自动恢复队列。`check` 返回 2 时请区分该状态与可恢复的中断，`resume` 对此状态返回 10。`--audit-only` 保留过滤后、配额前的 `eligible_resume_count`，实际派发量 `dispatch_batch_size` 始终为 0。只有站方可以确认判卷结果，不能用本地条数相减推断误报数量。

### 核实站方结论与实际待办

`--verified-only` 自动包含中断检查。它不按助手轮数高低决定是否允许恢复。单独使用旧参数 `--only-under-target` 会继续过滤高轮数记录，不能代替核实。没有可靠的站方对应关系时，保持只读并关注 `site_verdict_counts.unknown`。这个数代表没有已核对的配对记录。`breakdown_by_status` 仍然是本地估计，不能作为通过率。`review_counts` 说明每批候选为何被留在复核区。

只有在可信来源已将站方结果与当前工作区的**完整线程号**唯一对应时才使用 `record-review`。不要根据时间、总数、截图或线程前缀猜配。角色为本机操作员，脚本不登录网站，不自动采信外部聊天内容。不要把凭据放入记录。若没有这类对应关系，以下两个示例都不要执行。

- 对已确认通过的记录，单独执行 `python3 scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" record-review "$THREAD_ID" --verdict pass`。可选 `pass`（通过）、`excluded`（不计入）、`exempt`（豁免）、`pending`（待定）、`fail`（其他失败）。这些结论只拦截，不能授权恢复。前三类不会因日志变化自动解除。
- 仅当站方明确判为中断、原任务确有未完成工作、外部操作已核实且可继续时，执行 `python3 scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" record-review "$THREAD_ID" --verdict interrupted --unfinished`。此命令本身不启动模型。没有 `--unfinished` 仍会拦截。除 `INTERRUPTED_RESUMABLE` 外，若某条 `REVIEW_REQUIRED` 会话存在明确末轮报错/副本中断证据（如 `completion_error(other)`、`copy_conflict`）且无缺失工具、非 429/auth/cancelled、未触及交接阈值，也允许在人工核实后通过本命令授权按当前快照恢复一次。进程占用、凭据风险、缺失工具结果、限流、不可恢复或已完成的任务都不能靠此命令强制启动。
- **按 `response_id` 精确反查本地线程（当前站方现状与预留入口）**：实测核对显示，Codex rollout 日志的 `token_usage_record.payload` 中同时存有 `response_id` 与 `thread_id`，但 Pirten 当前的 `/quality` 判卷明细、`/usage` 页面及导出的 `usage_*.csv` 表头均**尚未展示** `response_id` 或 `thread_id`。若后续站方开放该字段，或你从可信来源/本地网关拿到了精确 `response_id`，可直接执行只读反查或精确绑定（严格校验 `token_usage_record.payload.response_id` 全等且只匹配唯一 36 位线程，拒绝前缀、消息文本伪造、多线程歧义与元信息不一致；未找到返回 `4`，歧义/不一致返回 `10`）：
  ```bash
  python3 scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" find-response "$RESPONSE_ID" --json
  python3 scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" record-review --response-id "$RESPONSE_ID" --verdict pass
  ```

本机记录保存在 `CODEX_HOME/relay_guard/reviews`，只含完整线程号、枚举结论、是否有待办、记录时间和副本元数据指纹。仅允许对同一份快照尝试一次，24 小时后过期。记录变化、审批损坏或已尝试时返回 10，禁止在巡检里重复签发。普通进程和已抢锁但尚未启动的恢复任务共同占用总配额，同一恢复进程与其锁只计算一次。启动前再次核对进程、配额、熔断、文件及复核结果。已使用的快照再次申请也返回 10。核实模式沿用 Codex 客户端原权限，不额外开启沙箱绕过选项。子进程日志不会原样转发。

### 配置体检、零盲区遮蔽中断审计与黑名单分类管理（缓存 v14）

从源头减少长会话中途断流和撞 100 轮 / 250K 压缩墙，建议每次上线或改配置后先跑一次只读体检（绝不回显任何环境变量密钥值）：

```bash
python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?}" doctor --workdir . --json
```

- 体检项涵盖：`wire_api = "responses"`、`supports_websockets = true`、`[features] responses_websockets_v2 = true`、顶层 `approvals_reviewer = "user"`（防 `403 · codex-auto-review`）、`env_key` 环境变量就绪状态、是否误开自动压缩或关闭历史/折叠推理密文（防「推理缺失或上下文接续失败」）、`AGENTS.md` 中的 `HANDOFF.md` 规范，以及传入 `--workdir` 时的 **GPL / AGPL / LGPL 开源许可检测** 与 **`.env` 未进 `.gitignore` 风险检测**。
- **官方合规硬门禁（缓存 v15）**：
  - **禁会话中途切换模型**：`resume` 启动前自动校验原会话 `session_model` 与当前 `config.toml` 的 `model`，不一致直接 `SKIP [MODEL_MISMATCH]`（退出码 10），严防切换模型导致会话未通过；
  - **禁 GPL / AGPL / LGPL & 未排除 `.env` 派发**：`codex_task_runner.py validate / tick / watch` 在派发前自动拦截声明 GPL/AGPL/LGPL 许可或含未排除 `.env` 的目录，避免「开源许可限制，不予采用」白耗额度或触发密钥泄露；
  - **400 密钥前置拦截禁反复重试 & 推理断裂自动封存**：`400` 前置拦截不消耗通过率也不新增记录，严禁误点撤回或原地死循环重试；触发「推理缺失/上下文接续失败」自动记入 `UNRECOVERABLE(reasoning_or_context_broken)` 提示新开会话；触发 `403 · codex-auto-review` 自动给出精准 `approvals_reviewer = "user"` 修复指引。
- 当某条会话 `assistant_rounds / api_rounds >= 68`（`--handoff-rounds`，适配单会话 **80 助手轮 / 95 次调用** 新上限）或最新 `input_tokens >= 180000`（`--handoff-tokens`）时，`check` / `plan` 会标记 `handoff_recommended: true`，`plan` / `resume` / `record-review --unfinished` 会以 `handoff_recommended` 拦截继续硬续，避免撞上 `assistant_turns_limit` 或 250K 压缩墙；命中 `assistant_turns_limit` 属于正常单会话封顶（不扣通过率、不触发 429/403），新开会话即可继续。
- **新规专项识别与硬停机止损（缓存 v20）**：精准区分 429 子类 **`临时请求保护`**（`rate_limit_429_temp_protection`，第 1 次触发降至 1 并发并冷却 ≥3 分钟，**连续第 2 次直接升级全局 `HALT_403` 硬停机并退出有界巡检**，绝不反复撞风控）、单会话上限 **`assistant_turns_limit`**（封存不误触发限流），以及 **`检测到企业内部项目`**（`internal_project_blocked`，单会话停用跳过、不误触发全局 `HALT_403`）。
- **零盲区中断审计**：`plan --audit-summary` / `plan --json` 新增 `secret_tainted_breakdown`（区分站方真实拒收 `relay_rejected` 与本地正则预警 `local_regex_only`）、`unrecoverable_breakdown`（区分软熔断 `retry_cap` 与硬阻断 `capped_100` / `context_wall` / `missing_tool_history` / `relay_secret`）以及 `masked_interrupted_report`，确保任何被遮蔽的 24 小时内中断会话都不会静默消失；同时精准解析 `turn_aborted.payload.reason = "interrupted"`。
- **黑名单分类查看与软熔断清理**：
  ```bash
  # 脱敏查看全部 unrecoverable.json 条目与分类统计
  python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?}" unrecoverable list --json
  # 仅清理因旧版/瞬时异常触发的 retry_cap 软黑名单，严保 100 上限 / 密钥 / 工具断裂硬阻断
  python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?}" unrecoverable clear-retry-caps --json
  ```

### 统一新任务与回补调度器（推荐给 Muse / 外部 Runner 唯一入口：`scripts/codex_task_runner.py`）

严禁外部 Runner 再手写临时批处理脚本（如 `run200.py` / `dispatch100.py`）或使用 `pkill codex` 切换项目。所有新任务与回补统一通过 [scripts/codex_task_runner.py](../scripts/codex_task_runner.py) 调度：

1. **按模板准备任务清单 `tasks.json`**（参考 [templates/tasks.example.json](../templates/tasks.example.json)，每条只放 1 个独立子模块 2~4 个文件），启动前先做只读预检（检查格式、目录存在性、重复 `(cwd, prompt)` 去重与密钥正则预检）：
   ```bash
   python3 -B scripts/codex_task_runner.py validate --tasks tasks.json --json
   ```
2. **日常高并发模式（总并发 22 = 最多 4 回补 + 其余新任务，挂 `--verified-only` 安全锁）**：
   ```bash
   python3 -B scripts/codex_task_runner.py --codex-home "${CODEX_HOME:?}" --max-concurrency 22 \
     tick --tasks tasks.json --hours 24 --max-resume-slots 4 --verified-only --json
   ```
3. **紧急断流抢救模式（纯回补、新任务恒为 0，如误杀/虚拟机重启后降并发期间）**：
   ```bash
   python3 -B scripts/codex_task_runner.py --codex-home "${CODEX_HOME:?}" --max-concurrency 2 \
     tick --rescue-only --hours 16 --interrupted-only --max-resume-slots 2 --json
   ```
4. **安全切换项目 / 暂停新派发（零 `pkill`，绝不触碰任何运行中的 `codex` 进程）**：
   ```bash
   python3 -B scripts/codex_task_runner.py --codex-home "${CODEX_HOME:?}" pause --reason "switch_project" --json
   python3 -B scripts/codex_task_runner.py --codex-home "${CODEX_HOME:?}" status --tasks tasks.json --json
   # 换好新 tasks.json 后再恢复派发
   python3 -B scripts/codex_task_runner.py --codex-home "${CODEX_HOME:?}" resume-dispatch --json
   ```
5. **人工验收有界后台模式（边做其他开发工作、边后台跑 1 条真实任务，跑完自动退出等你审代码）**：
   ```bash
   python3 -B scripts/codex_task_runner.py --codex-home "${CODEX_HOME:?}" --max-concurrency 1 \
     watch --tasks tasks.json --max-new-tasks 1 --stop-when-idle --interval 30
   ```
   - `--max-new-tasks N` 限制本次 `watch` 最多只新派 `N` 条任务（推荐 `1`），达到上限后不再读取后续清单；`--stop-when-idle` 在该条任务跑完（含必要的中断恢复）后自动退出，等待你人工审查代码产出；若命中 `HALT_403`（含连续 2 次「临时请求保护」）立即退出返回 `8`。
- 脚本**原样传递真实工程提示词**（不再给任务追加任何固定模板尾巴或轮数要求，安全守则与 `HANDOFF.md` 规范统一由项目/全局 `AGENTS.md` 承载），默认**仅自动恢复真正中途断流/异常中断的会话**（绝不对已正常结束的会话机械凑轮），子进程原始输出不回显日志，并直接联动 `codex_relay_guard.py` 的全局 429/403 熔断器与 `env_key` 预检。

### 每 8 分钟规划一次

```bash
python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?需指向原有的持久化目录}" --min-assistant-rounds 15 --max-concurrency 20 plan --hours 24 --verified-only --max-resume-slots 4 --json
```

- 仅从**本次** `dispatch_resume_queue` 提取候选。总并发 20，回补最多 4 路，扣除已占用的槽位。调度器应串行执行各次规划，避免两个调度器同时占用同一批空槽。遇到退出码 7 或 8 时暂停新派发，不停止运行中的进程。
- 每项先核对同一 `thread_id` 是否仍有未完成且可安全继续的任务。已合格、不计入、豁免、待判、操作结果不明或无法可靠匹配的记录都不自动运行。没有真实待办就结束。不得用时间戳或相近轮数猜测身份。不要从浏览器提取登录信息。
- 仅对核实后的原任务使用以下命令。`THREAD_ID` 来自本轮队列，`REMAINING_TASK` 只描述未完成事项和验收条件。凭据由原安全运行环境注入，不放进指令、日志或仓库。不要使用 `--force`，不要重新开会话。每项完成后按同一目录执行 `check`。仅输出必要的汇总信息，不共享原始日志。

```bash
python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?}" --min-assistant-rounds 15 --max-concurrency 20 resume "${THREAD_ID:?}" --verified-only --max-resume-slots 4 --timeout 1800 --jitter 2.5 --prompt "仅继续原任务中尚未完成的工作，先检查已有结果，避免重复执行。禁止 spawn_agent，禁止读取或输出凭据和认证头。待办为 ${REMAINING_TASK:?}"
python3 scripts/codex_relay_guard.py --codex-home "${CODEX_HOME:?}" --min-assistant-rounds 15 check "${THREAD_ID:?}" --json
```

重启后的第一次规划可把 `plan` 换为 `recover`，保留核实模式和并发上限，冷启动首批最多 5 路且仍受回补配额限制。`resume` 依旧需要相同的核实模式和并发上限。退出码 6 表示任务在运行或记录刚发生变化，10 表示需要复核，两种情况都不立即重试。

### 报告怎么读

| 字段或原因 | 实际用途 |
|---|---|
| `requested_min_assistant_rounds` 与 `effective_min_assistant_rounds` | 请求目标与生效下限。旧命令设置 16 时，已完整结束且满足其他本地条件的 15 轮记录不会仅为多一轮重跑。 |
| `buffer_only_count` | 本地已通过但低于额外目标的记录数，保留观察。 |
| `under_target_candidates` | 有效下限以下的本地候选数，尚未应用全部保护和配额。不能据此启动任务。 |
| `review_queue` 与 `review_counts` | 被规则隔离的记录及原因统计。复核区与槽位不足暂缓的队列独立。 |
| `at_or_above_floor` | 已达下限但有其他异常，例如末轮中断。核对原任务与站方判卷，禁止按轮数批量重跑。 |
| `no_interruption` | 没有检测到中断。完整短任务无需凑轮数。 |
| `estimates_disagree` | 本地助手轮数估计低于下限，但 API 估计已达下限。先核对站方。 |
| `missing_tool_output` / `check_rate_limit` | 工具结果不明或检测到末轮限流。先确认外部操作是否已发生、限流原因和站方结算。 |
| `audit_only` | 此次为只检查模式，派发队列为空。`--max-resume-slots 0` 表示不额外限额，不能用于暂停。 |
| `eligible_resume_count` / `dispatch_batch_size` | 过滤后候选数量与分配配额后本批可执行数量。 |

脚本只分析本地记录，未连接 Pirten 的账号后台。`OK` 仅代表本地检查通过。真实判卷以[质量明细](https://free.pirten.com/quality)为准。[站方模板](https://free.pirten.com/handoff)要求真实编程任务，助手回复与工具调用合计至少 15 轮。客户端上下文消息与本地用户提交次数无法直接换算。HTTP 429 也不能单独证明已获豁免。

## 一、中转站核心红线（必须严格遵守）

1. **绝不走官方账号、绝不发无工具纯问答**
   - `config.toml` 必须为 `model_provider = "custom"` + `requires_openai_auth = false` + `wire_api = "responses"`。
   - 必须通过完整的本地 `codex exec` / `codex exec resume` 编程代理执行，严禁无工具裸问答。
2. **合格线：`用户有效提问 ≥ 2 轮` 且 `真实助手回复 15–80 轮`（单会话上限 80 助手轮 / 95 次调用）**
   - 严禁新开 1–3 轮的小探活会话；**已达标即封存，新需求开新会话**；冷静期内**严禁点撤回**。
3. **长超时防掐断**
   - 单次 `codex exec` / `resume` 总超时至少 **`1800s`**，静默超时至少 **`900s`**；绝不强杀思考中的进程。
4. **严禁真实密钥与“示例凭据”进入上下文（防中转站直接作废整条会话）**
   - 中转站的敏感信息扫描器**不区分真假示例**！只要上下文（包括用户消息、写代码的工具入参、测试文件、或命令输出）出现长得像 Key/Token 的字符串（如 `sk-...`、`ghp_...`、`AKIA...`、JWT `eyJ...`、带密码的数据库连接串、`PRIVATE KEY`），哪怕是假示例，也会直接判整条会话“检测到密钥或登录凭据 / 不予采用”。
   - 提示词顶部必须强制写死两重禁令：① 严禁读取或打印 `.env`、`config.toml`、`auth.json`、`Env:` 等真实凭据；② **写示例代码和单元测试时也严禁硬编码类密钥格式的假凭据**（占位符一律用 `PLACEHOLDER_VALUE` 或短无关词）。
   - `codex_relay_guard.py` 会在 `scan` / `plan` / `recover` / `resume` 前对整份 `rollout-*.jsonl` 做 12 类凭据特征预检：一旦旧会话历史已包含示例凭据，直接标为 `[SECRET_TAINTED]`（退出码 `3`）并在本地拦停，绝不再送去 `resume` 踩红牌。

---

## 二、高并发（例如 20 并发）下的调度、回补与“进行中会话”铁律

### 1. 回补怎么处理？（共享总槽位 + 回补优先 + 原子锁 + 错峰）
- **回补与新开共享总上限（20 槽）**：严禁在已经跑满 20 个新会话的同时再额外拉起回补导致冲破 20 并发。每次调度前先跑 `--max-concurrency 20 plan --json`：
  - `free_slots = effective_max_concurrency - active_slots`；
  - 空出的槽位**优先分配给待回补旧会话**（且越接近 15 轮的越优先救活），剩余空槽才用来开新会话。
- **单 `thread_id` 操作系统级原子锁**：`codex_relay_guard.py resume` 会先在 `CODEX_HOME/relay_guard/lock_<thread_id>.json` 原子建锁（`O_CREAT | O_EXCL`）写入 PID，彻底杜绝 20 路并发里两个 worker 同时 `resume` 同一个旧会话；僵尸锁自动清理。
- **错峰启动（防突发 429）**：严禁同一秒齐刷刷拉起 20 个进程，每拉起 1 个并发随机错峰 **`1.5–3.0 秒`**（`resume` 默认内置 `--jitter 2.5`）。

### 2. 进行中的会话怎么处理？（20 并发三重精准判定）
在 20 并发下，本机随时有多个 `codex` 进程在跑，因此不能简单靠“有进程就全算运行中”。脚本按以下三重规则精准识别 `[RUNNING]`：
1. **原子锁校验**：`lock_<thread_id>.json` 存在且对应 PID 存活 → 100% 精准 `[RUNNING]`；
2. **存活进程命令行匹配**：本机存活 `codex` 进程命令行含该 `thread_id` → 100% 精准 `[RUNNING]`；
3. **未名新建进程兜底**：仅当存在尚未在命令行携带 UUID 的新建 `codex exec` 进程且该 `.jsonl` 处于 300s 保护期（或 90s 热写入期）内 → 判 `[RUNNING]`。

**处理原则**：
- `[RUNNING]` 会话只占并发槽位，**严禁并发 `resume`（脚本以退出码 `6` 硬拦截）、严禁强杀**；
- 只有进程自然退出、脱离 `RUNNING` 后，才用 `check` 决定封存还是进入回补队列。

---

## 三、遇到 `429` 和 `403 / 401` 怎么办？（全局熔断器）

所有并发 worker 共享同一个本地熔断器状态文件：`CODEX_HOME/relay_guard/circuit_breaker.json`。

### 1. 遇到 `429 Too Many Requests`（限流 / 并发超载）
- **绝不允许 20 路并发一起死循环重试！**
- 任意 1 路遇到 `429`，立刻触发全局冷却（`codex_relay_guard.py resume` 会自动触发；外部自写启动器也要调用 `python codex_relay_guard.py breaker --trip-429`）：
  1. **立刻暂停一切新开会话和新的回补拉起**（`plan` 和 `resume` 均返回退出码 `7`）；
  2. **不要强杀已经在正常流式跑的其他并发**，让它们自然结束，避免制造“回复中途结束 / 缺工具结果”；
  3. **全局指数退避冷却**：第 1 次 `60s`、第 2 次 `120s`、第 3 次 `240s`（上限 `600s`，叠加 `5–15s` 随机抖动）；
  4. **AIMD 自动降并发**：每撞一次 429，建议并发上限立刻减半（`20 → 10 → 5 → 2`）；冷却结束后先放少量任务跑通，每成功 1 次再 `+1` 缓慢回升，彻底消除反复撞墙。

### 2. 遇到 `403 Forbidden` 或 `401 Unauthorized`（账号/Key 停用、风控封禁）
- **`403 / 401` 是致命停机信号，绝不重试、绝不私自切回官方 OpenAI 账号！**
- 任意 1 路收到 `403` / `401`，立刻触发 **全局硬停机 `HALT_403`**（`resume` 自动触发，外部可调 `python codex_relay_guard.py breaker --trip-403`）：
  1. 熔断器永久锁死（`plan`、`resume`、`breaker` 均返回退出码 `8`），**停止一切新开与回补**；
  2. 立刻告警人工介入检查中转站后台与 API Key；
  3. 问题解决并换好配置后，必须由人工/确认指令显式执行：
     ```bash
     python scripts/codex_relay_guard.py --max-concurrency 20 breaker --reset
     ```
     才会解除硬停机恢复调度。

---

## 四、Muse 等云端电脑随时可能重启怎么办？（持久化 + 灾后自愈）

云端沙箱/云桌面重启时会直接强杀所有运行中的 `codex` 进程，且容器重启后 PID 会重新从 1 分配。必须严格按以下 4 步配置：

1. **第一铁律：把 `CODEX_HOME` 放到持久化挂载盘（绝不能留在临时系统盘！）**
   - 例如在 Muse 云端启动环境里显式设置：
     ```bash
     export CODEX_HOME="/workspace/.codex"   # 替换为你云端重启不丢文件的持久化目录
     ```
   - 这样重启后 `config.toml`、`sessions/**/rollout-*.jsonl` 和 `relay_guard/`（熔断器、黑名单）全部完整保留，才能原会话回补。
2. **开机第一时间运行 `recover`（不要直接满并发开跑！）**
   ```bash
   python scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" --max-concurrency 20 recover --hours 24 --reboot-warmup-concurrency 5 --json
   ```
   - **自动消灭 PID 复用假死锁**：每个原子锁都绑定了内核级 `boot_id`（Linux `/proc/sys/kernel/random/boot_id` / Windows 启动时间）；一旦云端重启，`boot_id` 变化，`recover` 会瞬间清掉全部旧周期的僵尸锁，绝不误判 `[RUNNING]`。
   - **冷启动限速防重启 429**：默认首批只放 `5` 路错峰（`2~4s` 抖动）救活旧会话，跑通后再恢复高并发。
3. **按优先级救活被重启掐断的会话（加 `--after-reboot`）**
   - `recover` 自动把待救队列排好序：**先补 `NEED_RESUME` → 再救思考阶段中断（`missing_tool_count == 0`）→ 最后试救工具调用瞬间中断（`missing_tool_count > 0`）**。
   - 试救命令：
     ```bash
     python scripts/codex_relay_guard.py --codex-home "$CODEX_HOME" resume <thread_id> \
       --after-reboot --timeout 1800 --jitter 3.0 \
       --prompt "云端环境刚刚重启恢复，请在同一会话继续完成未尽的修改、测试与验证，严禁读取或打印任何密钥或 config.toml。"
     ```
4. **断裂工具历史自动入黑名单，绝不死循环**
   - 若某条会话不幸被重启掐死在“工具已发出、结果未回传”瞬间，试救一次后中转站返回 `No tool output found for function call` 等错误，脚本会自动将其记入 `relay_guard/unrecoverable.json`（退出码 `3`），后续 `plan`/`recover`/`scan --only-unqualified` 自动跳过，不再浪费额度死循环重试。

---

## 五、通用 CLI 示例（手动排查，未加 Muse 的自动派发过滤）

```bash
# 1. 每轮调度前先做并发槽位规划（自动检查 429/403 熔断、跳过 RUNNING、优先排回补）
python scripts/codex_relay_guard.py --max-concurrency 20 plan --hours 24 --json

# 2. 对 plan 返回的 dispatch_resume_queue 逐个错峰原地回补（内置原子锁 + 429/403 熔断 + 0.177.4 兼容）
python scripts/codex_relay_guard.py --max-concurrency 20 resume <thread_id> \
  --timeout 1800 --jitter 2.5 \
  --prompt "继续完成真实的测试、边界检查与验收，严禁读取或打印任何密钥、.env 或 config.toml。"

# 3. 单会话跑完后本地检查（退出码: 0=本地通过, 2=需检查, 3=不可续跑, 4=未找到, 6=运行中）
python scripts/codex_relay_guard.py check <thread_id> --json

# 4. 外部自写 worker 若收到 429 / 403，立刻同步写入全局熔断器
python scripts/codex_relay_guard.py breaker --trip-429 --reason "worker-5 hit 429"
python scripts/codex_relay_guard.py breaker --trip-403 --reason "worker-2 hit 403 account disabled"

# 5. 403 人工排查换 Key 后手动解除硬停机
python scripts/codex_relay_guard.py --max-concurrency 20 breaker --reset
```

---

## 六、线上实战必守三条防坑铁律

1. **所有给 Codex 的提示词必须明确禁止内部派生子代理**：
   - 在每次任务/回补 prompt 里显式加上：`严禁调用 spawn_agent 派生内部子代理，请在当前单会话内直接完成修改、测试与验证`。
   - 否则 Codex 内部派生出的子代理 `thread_id` 同样会消耗中转站额度并被单独判分，极易产生大量 `<15` 轮短会话与 `turn_aborted` 中断。
2. **0 轮会话自动归类 `ZERO_ROUND_SKIP`，严禁复活**：
   - 对应中转站后台“不计入 / 太短不计”，不影响通过率；脚本已自动跳过，避免浪费并发槽位。
3. **同一会话多份 rollout 副本自动按 `thread_id` 去重**：
   - Codex CLI `0.177.4` 每次 `resume` 会写新 rollout 文件；脚本自动聚合所有副本（任一副本命中密钥/认证头则整体永久标为 `SECRET_TAINTED` 禁跑）。

---

## 七、多账号自动隔离与一键切号（换 Key 不串号、零手动建目录）

当某个账号触发 `429` 限流/每日额度耗尽需要临时换号继续跑任务时，**只需更新环境中的新 API Key，无需手动建目录、改路径或删除旧账号会话**：

1. **首次初始化（在原账号仍生效时执行一次，或首次 `tick` 自动完成）**：
   ```bash
   python3 -B scripts/codex_task_runner.py --codex-home "$CODEX_HOME" accounts --bind-primary --json
   ```
2. **换新账号 Key 后直接切号或直接跑 `tick`（全自动隔离）**：
   ```bash
   # 方式 A：换全新独立账号 Key 后一键隔离切号（推荐）
   python3 -B scripts/codex_task_runner.py --codex-home "$CODEX_HOME" switch-account --label acc2 --json

   # 方式 A2：同账号下新建/轮换了第二把 Key 时，直接绑回原账号目录（保留历史会话，绝不建空目录）
   python3 -B scripts/codex_task_runner.py --codex-home "$CODEX_HOME" switch-account --bind-to primary --json

   # 方式 B：直接用单实例常驻 watch（内置 --env-file 每轮热加载 + 重启安全防重，替代手写 while 循环）
   python3 -B scripts/codex_task_runner.py --codex-home "$CODEX_HOME" --max-concurrency 2 watch --tasks tasks.json --hours 24 --max-resume-slots 2 --env-file ~/.codex_env --interval 60
   ```
3. **脚本自动完成的防翻车动作**：
  - **严格反凑轮 / 反模板刷量（对标 S/A 档真实工程质量）**：`codex_task_runner.py` 原样发送你的真实工程提示词，不拼接任何固定模板或目标轮数尾巴；默认只恢复真正中途断流/未闭合会话（`INTERRUPTED_RESUMABLE`），绝不对已正常收尾会话强制追问凑轮，避免触发站方 C 档（机械凑轮/空转无推进/脚本刷量）断额或停权风控。
  - **OS 原子硬并发闸门（零超发）**：无论新任务 worker、回补 worker 还是直接调用 `codex_relay_guard.py resume`，启动 `codex` 前一律必须抢占 `relay_guard/concurrency_slots/slot_*.lock` 原子槽位并复核本机存活 `codex` 进程数，从内核原语杜绝并发超发；
   - **429 精准分型与单路探路**：自动区分 `rate_limit_429_concurrency`（并发超限，短冷却 30s 起）与 `rate_limit_429_daily_quota`（日额用尽，60s 指数退避），且 2 并发账号撞 429 后降为 **1 并发单路探路**，成功后再自动回升；
   - **单向指纹识别（绝不落盘明文 Key）**：仅计算 `SHA-256` 12 位不可逆指纹 `acct_<12hex>`，所有日志与 `account_registry.json` 零密钥明文；
   - **独立子目录隔离**：新账号自动隔离到 `$CODEX_HOME/relay_guard/accounts/acct_<12hex>/`，仅复制干净的 `config.toml` 与 `AGENTS.md`，**绝不复制**旧账号的 `sessions/`、`state_*.sqlite`、`auth.json` 与 `circuit_breaker.json`；
   - **独立熔断与回补队列**：旧账号的 `429` 冷却和待回补会话绝不会串到新账号上；
   - **安全冻结旧账号（零 `pkill`）**：自动把旧账号标记为切换暂停，等待旧账号仍在运行的 `codex` 自然收尾，绝不杀进程；
   - **跨账号任务清单去重**：同一份 `tasks.json` 里旧账号已完成或正在跑的任务自动跳过，因 `429` 失败的任务新账号自动接力完成；
   - **无损切回原账号**：额度恢复后把环境变量换回原账号 Key，脚本自动匹配回原 `$CODEX_HOME` 并解除切换暂停，原账号未补完的会话毫发无损。
