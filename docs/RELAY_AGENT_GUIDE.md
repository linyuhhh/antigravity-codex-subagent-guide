# 给外部 AI / Runner 的中转站 Codex 调用与回补操作手册（兼容 Codex CLI 0.177.4 ~ 0.180+）

> 将本手册与 `scripts/codex_relay_guard.py` 一起交给你的 AI / Runner，可彻底解决五大高频问题：**助手轮数不足、回补时误撞正在运行中的会话、误新开对话、中途掐断/缺工具结果、以及密钥泄露作废**。

---

## 一、中转站核心红线（必须严格遵守）

1. **绝不走官方账号、绝不发无工具纯问答**
   - `config.toml` 必须配置 `model_provider = "custom"` + `requires_openai_auth = false` + `wire_api = "responses"`。
   - 必须通过完整的本地 `codex exec` / `codex exec resume` 编程代理执行，严禁发不带编程工具和系统指令的裸问答请求。
2. **合格线：同一会话内 `用户有效提问 ≥ 2 轮` 且 `真实助手回复 15–100 轮`**
   - 严禁新开 1–3 轮的小探活/测试会话。
   - **已达标即封存**：一旦某会话满足 `用户 ≥ 2 轮 && 助手 ≥ 15 轮` 并完成当前任务，下一个新独立需求应开**新会话**，既能多攒合格记录又能保持短上下文与更快速度。
   - **严禁点“撤回”**：冷静期未达标会话只能用原 `thread_id` 原地 `resume` 补完真实测试/验证，点撤回会计入未通过并直接拉低通过率。
3. **绝不短超时强杀进程（防“回复中途结束”与“工具结果缺失”）**
   - `codex exec` / `codex exec resume` 总超时至少设 **`1800s`（30 分钟）**，无输出静默看门狗至少设 **`900s`（15 分钟）**。
   - 模型在 `ultra` / `xhigh` 档位下深度思考 1–4 分钟不吐字属于正常现象，**严禁中途 kill 进程**。
4. **严禁密钥/登录凭据进入会话上下文（防直接作废）**
   - 每次发给 Codex 的提示词顶部强制写明：**严禁读取或打印 `.env`、`config.toml`、`auth.json`、`Get-ChildItem Env:`、`cmdkey` 或任何含 `sk-` / `ghp_` / `Bearer` / 密码的文件与日志**。

---

## 二、回补时遇到“正在进行中（RUNNING）”的会话怎么处理？

这是多任务/并发场景最容易踩的坑——**正在正常干活的会话，在落盘日志里同样表现为 `task_started > task_complete` 且轮数尚未到 15**。必须按以下 4 条铁律处理：

1. **先识别、再跳过**：执行巡检时加上 `--skip-running`（或过滤掉 `status == "RUNNING"`），**绝对不要把正在跑的会话误判成“被掐断”或“不足 15 轮”**。
2. **严禁并发 `resume`（防撞流）**：同一个 `thread_id` 只要处于 `RUNNING`，严禁再发第二条 `codex exec resume`，否则会直接破坏会话状态或触发中转站断流报错（`codex_relay_guard.py resume` 已内置硬锁，检测到 `RUNNING` 会以退出码 `6` 直接拦截）。
3. **严禁强杀或提前掐断**：默认有 **300 秒（5 分钟）** 的活跃静默保护窗口 + 存活进程命令行检测；只要检测到 `codex` 进程仍在运行或在保护期内，就**安静等它自然结束**。
4. **自然结束后再复核**：等进程退出后再运行 `check <thread_id>`；如果此时仍 `< 15` 轮，状态会自动变成 `[NEED_RESUME]`，再安全原地补跑即可。

---

## 三、如何精确判断旧会话是否 ≥15 轮，以及能否检查/恢复被掐断的旧会话？

**不要相信前端 UI 或自定义日志里的 `steps.length` 或工具个数**（经常把中间说明文本多算一步，虚高 30%–45%）。

唯一准确的准绳是 Codex CLI 原生落盘的 `CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`：
- **用户轮数**：优先统计 `turn_context`（`0.177.4` 若缺省自动回退 `event_msg:user_message` / `task_started`）。
- **真实助手回复轮数**：优先统计 `token_usage_record`（`0.177.4` 自动回退至按 `total_tokens` 去重的 `event_msg:token_count` 或 `response_item` 兜底，与中转站后端 1:1 对齐）。
- **被掐断的旧会话能不能查到？** **100% 能查到**：进程已退出且过保护期后，凡 `task_started > task_complete` 或 `function_call/custom_tool_call` 与 `*_output` 的 `call_id` 差集非空，脚本会精准标为 `[INTERRUPTED_RESUMABLE]`。
- **被掐断的旧会话能不能继续对话？**
  - **思考/文本回复阶段断掉（`missing_tool_count == 0`）**：**可以直接继续！** 用原 `thread_id` 执行 `resume` 就能在原会话无缝接上并补满 15 轮。
  - **工具刚发出、结果还没回传就被强杀（`missing_tool_count > 0`）**：可尝试用 `codex_relay_guard.py resume` 试救一次；若中转站直接报缺工具结果错误拒收不闭合历史，则该条无法续跑，应立刻调大超时（`>=1800s`）防止以后再强杀。
  - **疑似密钥泄露（`[SECRET_TAINTED]`）**：不能续跑，中转站已作废。

---

## 四、标准 CLI 工作流（直接调用 `codex_relay_guard.py`）

### 1. 巡检最近 24 小时旧会话（自动跳过正在运行中的会话）
```bash
# 查看全部未达标/进行中/被掐断会话
python scripts/codex_relay_guard.py scan --hours 24 --only-unqualified

# 自动回补前：跳过正在运行的会话，仅列出可安全处理的旧会话（JSON 供 AI 直接解析）
python scripts/codex_relay_guard.py scan --hours 24 --only-unqualified --skip-running --json

# 若另一个 AI 使用独立 CODEX_HOME：
python scripts/codex_relay_guard.py --codex-home "D:\path\to\codex_home" scan --hours 24 --only-unqualified --skip-running --json
```

### 2. 单会话精准验收
```bash
python scripts/codex_relay_guard.py check <thread_id> --json
```
退出码约定：
- `0`：`OK`（已达标合格，封存即可）
- `2`：`NEED_RESUME` 或 `INTERRUPTED_RESUMABLE`（需原地 `resume` 补完）
- `3`：`SECRET_TAINTED`（疑似密钥泄露，禁止续跑）
- `4`：未找到该 `thread_id`（核对 `--codex-home` 是否正确，**严禁因此新开对话**）
- `6`：`RUNNING`（**正在运行中，禁止操作，继续等待**）

### 3. 安全原地回补（兼容 Codex CLI 0.177.4，杜绝误新开与并发撞流）
```bash
python scripts/codex_relay_guard.py resume <thread_id> \
  --timeout 1800 \
  --prompt "请在同一会话中继续完成真实的代码测试、边界核验与回归报告，严禁读取或打印任何密钥、.env、auth.json 或 config.toml。"
```
内部实际执行的兼容 `0.177.4` 命令格式为：
```bash
codex exec -C "<原cwd>" --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox resume <thread_id> "<prompt>"
```
- 找不到 `<thread_id>` → 退出码 `4` 拒绝执行（绝不新开对话）；
- 会话仍在运行中 → 退出码 `6` 拒绝执行（绝不并发撞流）；
- 跑完后自动再次 `check` 汇报最新 `user_turns` / `assistant_rounds` 与是否达标。
