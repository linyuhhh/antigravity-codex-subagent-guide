# 给外部 AI / Runner 的中转站 Codex 高并发调用与回补操作手册（兼容 Codex CLI 0.177.4 ~ 0.180+）

> 将本手册与 `scripts/codex_relay_guard.py` 一起交给你的 AI / Runner，可完整覆盖 **1–20 并发** 下的六大核心风控：精确 ≥15 轮判定、进行中会话隔离、回补抢槽与原子锁、被掐断会话恢复、**429 全局限流降速**、**403/401 全局硬熔断**，以及防密钥泄露。

---

## 一、中转站核心红线（必须严格遵守）

1. **绝不走官方账号、绝不发无工具纯问答**
   - `config.toml` 必须为 `model_provider = "custom"` + `requires_openai_auth = false` + `wire_api = "responses"`。
   - 必须通过完整的本地 `codex exec` / `codex exec resume` 编程代理执行，严禁无工具裸问答。
2. **合格线：`用户有效提问 ≥ 2 轮` 且 `真实助手回复 15–100 轮`**
   - 严禁新开 1–3 轮的小探活会话；**已达标即封存，新需求开新会话**；冷静期内**严禁点撤回**。
3. **长超时防掐断**
   - 单次 `codex exec` / `resume` 总超时至少 **`1800s`**，静默超时至少 **`900s`**；绝不强杀思考中的进程。
4. **严禁密钥/凭据进入上下文**
   - 提示词顶部写死禁令：严禁读取/输出 `.env`、`config.toml`、`auth.json`、`Get-ChildItem Env:`、`cmdkey` 或任何 `sk-` / `ghp_` / `Bearer` 字符串。

---

## 二、高并发（例如 20 并发）下的调度、回补与“进行中会话”铁律

### 1. 回补怎么处理？（共享总槽位 + 回补优先 + 原子锁 + 错峰）
- **回补与新开共享总上限（20 槽）**：严禁在已经跑满 20 个新会话的同时再额外拉起回补导致冲破 20 并发。每次调度前先跑 `plan --max-concurrency 20 --json`：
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
     python scripts/codex_relay_guard.py breaker --reset --max-concurrency 20
     ```
     才会解除硬停机恢复调度。

---

## 四、标准 CLI 工作流（直接接入你的调度循环）

```bash
# 1. 每轮调度前先做并发槽位规划（自动检查 429/403 熔断、跳过 RUNNING、优先排回补）
python scripts/codex_relay_guard.py --max-concurrency 20 plan --hours 24 --json

# 2. 对 plan 返回的 dispatch_resume_queue 逐个错峰原地回补（内置原子锁 + 429/403 熔断 + 0.177.4 兼容）
python scripts/codex_relay_guard.py --max-concurrency 20 resume <thread_id> \
  --timeout 1800 --jitter 2.5 \
  --prompt "继续完成真实的测试、边界检查与验收，严禁读取或打印任何密钥、.env 或 config.toml。"

# 3. 单会话跑完后精确验收（退出码: 0=合格, 2=需回补, 3=密钥染毒, 4=未找到, 6=运行中, 7=429冷却, 8=403硬停机）
python scripts/codex_relay_guard.py check <thread_id> --json

# 4. 外部自写 worker 若收到 429 / 403，立刻同步写入全局熔断器
python scripts/codex_relay_guard.py breaker --trip-429 --reason "worker-5 hit 429"
python scripts/codex_relay_guard.py breaker --trip-403 --reason "worker-2 hit 403 account disabled"

# 5. 403 人工排查换 Key 后手动解除硬停机
python scripts/codex_relay_guard.py breaker --reset --max-concurrency 20
```
