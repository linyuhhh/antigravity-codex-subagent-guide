---
trigger: always_on
description: 调用中转站 Codex 子代理（agy-powertools_external）的全局铁律：仅走中转站、保持 ultra 与 full-access、满足中转站合格判定且不产生需回补的短会话
---

# 中转站 Codex 子代理调用铁律

通过 `agy-powertools_external` 调用本地 Codex 子代理时，必须严格遵守以下规则：

1. **先识别账号模式，绝不擅自切换账号**
   - 每次新对话首次调用 Codex 前，只读核对 `~/.codex/config.toml`（绝不打印密钥值）：
     - 若顶层设置了中转站 `model_provider`（如 `"custom"` / `"pirten"`），必须严格遵守本文件全部中转站铁律，推荐同时开启 `approvals_reviewer = "user"`、`supports_websockets = true`、`[features] responses_websockets_v2 = true` 并用 `env_key` 注入凭据。
     - 若处于官方账号模式（未设置第三方 `model_provider`），不私自改回中转站配置。
   - 遇到 `403 / 401` 或账号停用直接停止并报告；遇到 `429 Too Many Requests` 停止等待，不循环重试。

2. **固定权限与推理档位**
   - 每次调用 `external_worker_run` 必须显式传入 `permission: "full-access"`。
   - 默认省略 `target` 和 `reasoningEffort`（继承用户在 Powertools 中配置的模型与 `ultra` 档位），除非用户当次明确要求切换，否则不私自降档。

3. **仅走完整编程代理，禁止无工具请求**
   - 一律使用 `external_worker_run` 调用本地 Codex CLI，严禁对中转站调用无工具的 `external_ask` 或纯问答请求（避免触发“缺少编程助手的系统指令 / 未提供编程工具”或 HTTP 400）。
   - 若中转站仅支持纯文本：图片、视频查看与本机桌面 GUI 操作由主代理完成，将纯文本事实与客观目标交给 Codex 自主设计实现，不对 Codex 做过度微操。

4. **单会话真实工程闭环（对标 S/A 档，严禁机械凑轮与短探活）**
   - **禁止新开短探活/测试会话**：检查 Codex 是否可用只查本地 `config.toml` 和 `external_list_workers`，绝不新开 1–3 轮的小会话做探活。
   - **真实多文件工程闭环，严禁机械凑轮或批量合成玩具题**：围绕真实代码仓问题走完「定位 → 改码 → 编译/测试验证 → 发现问题纠偏」完整闭环（不唯长度/轮次，严禁为了凑轮数对已完成任务机械追问空转，避免触发站方 C 档清退）。
   - **合理规划任务粒度与自然多轮交互（基础 15–100 轮）**：不要把中等任务拆成多个零碎短会话；在同一 `sessionId` 内按真实研发节奏推进（第 1 轮完成实现与自测，主代理审查产出后如确有真实待修点/边界验收需求，在同 `sessionId` 发出具体纠偏反馈）。
     - 注意：不可直接把 Powertools 的 `steps` 总数等同于中转站助手轮数（`steps` 包含中间说明文本，通常虚高 30%–45%）；应按“含 `toolCalls` 的 step 数 + 每轮末尾纯文本总结”核对真实助手轮数。
     - **已完成即自然收口，新独立需求开新会话**：当前真实工程目标完整验收通过后即正常收口，不再往已完工会话里强行凑轮或叠加无关新需求。
   - **严防触及 100 次上限与 250K 压缩墙**：提示词中始终给出精确文件与编译器路径，明确禁止全盘扫盘、禁止 Codex 内部再派生 `spawn_agent` 子代理、禁止开启上下文压缩；长任务接近 **78~80 轮** 或 **180K~200K token** 时先写五段式 `HANDOFF.md` 并开新会话接力（可配合 `templates/AGENTS.pirten.md` 与 `codex_relay_guard.py doctor` 检查）。

5. **绝不中途打断或误撤回**
   - 后台运行且 `wakeArmed: true` 时立即结束回合等待自动唤醒，绝不中途终止/取消正在执行的 Codex 流（避免“工具执行结果缺失”或“助手回复中途结束”）。
   - 如遇冷静期未达标会话，只能通过 `resume` 同一 `sessionId` 补完真实任务，绝不随意撤回普通合格/待定会话（官方例外：标记为「不重复计奖」的会话撤回不扣通过率）。

6. **Windows 执行卫生与效率**
   - 派单时提醒 Codex：在 Windows 下优先编写简短 `.py` 脚本执行，避免在 PowerShell 中写复杂多层引号内联命令（减少无谓语法 `exit 1` 重试）。
   - 派单时提醒 Codex：数值/回归自检采用轻量合理样本量（如几百组），避免在 `ultra` 模式下自发跑几十万帧重仿真导致单次耗时过长。
