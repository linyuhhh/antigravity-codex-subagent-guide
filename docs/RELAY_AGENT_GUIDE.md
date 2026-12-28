# 给外部 AI / Runner 的中转站 Codex 调用与回补操作手册

> 将本文件与同仓库的 `scripts/codex_relay_guard.py` 一起交给你的 AI / Runner，可彻底解决：**助手轮数不足、误新开对话、中途掐断/缺工具结果、以及密钥泄露作废**四大高频问题。

---

## 一、中转站核心红线（必须严格遵守）

1. **绝不走官方账号、绝不发无工具纯问答**
   - `config.toml` 必须为 `model_provider = "custom"` + `requires_openai_auth = false` + `wire_api = "responses"`。
   - 必须通过完整的本地 `codex exec` / `codex exec resume` 编程代理执行，严禁发不带编程工具和系统指令的裸问答请求。
2. **合格线：同一会话内 `用户有效提问 ≥ 2 轮` 且 `真实助手回复 15–100 轮`**
   - 严禁新开 1–3 轮的小探活/测试会话。
   - **已达标即封存**：一旦某会话满足 `用户 ≥ 2 轮 && 助手 ≥ 15 轮` 并完成当前任务，下一个新独立需求应开**新会话**，既能多攒合格记录又能避免上下文过长降速。
   - **严禁点“撤回”**：冷静期未达标会话只能用原 `thread_id` 原地 `resume` 补完真实测试/验证，点撤回会直接拉低通过率。
3. **绝不短超时强杀进程（防“回复中途结束”与“工具结果缺失”）**
   - `codex exec` / `codex exec resume` 总超时至少设 **`1800s`（30 分钟）**，无输出静默看门狗至少设 **`900s`（15 分钟）**。
   - 模型在 `ultra` / `xhigh` 档位下深度思考 1–3 分钟不吐字属于正常现象，**严禁中途 kill 进程**。
4. **严禁密钥/登录凭据进入会话上下文（防直接作废）**
   - 在每次发给 Codex 的提示词顶部强制写明：**严禁读取或打印 `.env`、`config.toml`、`auth.json`、`Get-ChildItem Env:`、`cmdkey` 或任何含 `sk-` / `ghp_` / `Bearer` / 密码的文件与日志**。

---

## 二、如何精确判断旧会话是否 ≥15 轮、以及是否被掐断？

**不要相信前端 UI 或自定义日志里的 `steps.length` 或工具个数**（经常虚高 30%–45%）。

唯一准确的准绳是 Codex CLI 原生落盘的 `CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`：
- **用户轮数** = `type == "turn_context"` 的条数
- **真实助手回复轮数** = `type == "token_usage_record"` 的条数（与中转站后端 1:1 对齐）
- **是否中途被掐断** = `event_msg:task_started` 数量 `>` `event_msg:task_complete` 数量
- **是否缺失工具结果** = `function_call / custom_tool_call` 的 `call_id` 集合中有未匹配到 `*_output` 的项

---

## 三、标准 CLI 工作流（直接调用 `codex_relay_guard.py`）

### 1. 检查最近 24 小时所有未达标或被掐断的旧会话
```bash
python scripts/codex_relay_guard.py scan --hours 24 --only-unqualified
# 若另一个 AI 使用独立 CODEX_HOME，显式传入：
python scripts/codex_relay_guard.py --codex-home "D:\path\to\codex_home" scan --hours 24 --only-unqualified --json
```

脚本会直接把每条旧会话分类：
- `[OK]`：已达标合格，封存即可。
- `[NEED_RESUME]`：用户 `< 2` 轮或助手 `< 15` 轮，**可直接原地 `resume` 补完**。
- `[INTERRUPTED_RESUMABLE]`：**之前被掐断的旧会话**（`task_started > task_complete` 或缺工具结果）——脚本能精准扫出来；你可以尝试用原 `thread_id` 执行 `resume` 续跑补完（注：如果中断恰好发生在“已发出工具调用但未回传结果”的瞬间，部分中转站会拒收不闭合的历史，此时只能避免下次再强杀，不要反复死循环重试）。
- `[SECRET_TAINTED]`：命中疑似密钥/凭据，中转站已作废，**切勿续跑**。

### 2. 每次跑完一轮后验收单个会话是否达标
```bash
python scripts/codex_relay_guard.py check <thread_id> --json
```
- 退出码 `0`：已达标合格，可以结束。
- 退出码 `2`：未满 15 轮 / 未满 2 用户轮 / 被掐断，**必须原地 `resume`**。
- 退出码 `3`：疑似密钥污染，停止续跑。
- 退出码 `4`：找不到该 `thread_id`（检查 `CODEX_HOME` 是否传错）。

### 3. 安全原地回补（从代码层面杜绝“回补变新开”）
```bash
python scripts/codex_relay_guard.py resume <thread_id> \
  --timeout 1800 \
  --prompt "请在同一会话中继续完成真实的代码测试、边界检查与验收报告，严禁读取或打印任何密钥、.env 或 config.toml。"
```
- 如果找不到 `<thread_id>`，脚本会直接报错退出，**绝对不会悄悄帮你新开一个对话**；
- 自动沿用原会话 `cwd`，默认 `1800s` 长超时，跑完自动再次 `check` 输出最新精确轮数。
