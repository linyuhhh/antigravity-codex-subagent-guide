# Codex 调度台（Antigravity 侧栏插件 + 本机 Web 共用控制台）设计文档

- **日期**：2027-01-01
- **插件 ID**：`agy-codex-relay-dashboard`
- **代码仓库**：`antigravity-codex-subagent-guide/plugin/agy-codex-relay-dashboard/`
- **安装目录**：`~/.gemini/config/plugins/agy-codex-relay-dashboard/`

## 1. 目标与背景
将现有的 `codex_task_runner.py` 与 `codex_relay_guard.py` 包装为免命令行操作的双模可视化控制台：
- **Antigravity 原生侧栏模式**：通过 `SIDECAR_UI_ENTRYPOINT_AUX_PANE` 注入右侧 Aux Pane，遵守 `ANTIGRAVITY_SIDECAR_WEB_PORT` 与 `ANTIGRAVITY_SIDECAR_UI_TOKEN` 鉴权并挂载 `/preload.js`，完全不受 Antigravity / Powertools 更新覆盖。
- **独立本机 Web 模式**：同一套零依赖 Node.js 服务 + 单页前端支持在 Windows / Linux / Muse 上直接通过 `127.0.0.1:<port>` 浏览器打开。

## 2. 方案对比与选型
- **方案 A（采用）：零依赖 Node.js Sidecar + 单页中文暗色 UI，复用现有 Python `--json` 接口**
  - 优点：零 npm 构建依赖、安装即用、与 `codex_task_runner.py` 保持单一事实源、窄侧栏与宽屏浏览器自适应。
- **方案 B（放弃）：重写全套调度与风控逻辑到 TypeScript**
  - 缺点：与 Python 核心逻辑分叉，维护双份规则极易漂移。
- **方案 C（放弃）：仅做只读监控页**
  - 缺点：仍需回到终端启停、导清单、调并发和导出报告，未解决用户核心痛点。

## 3. 核心功能边界
1. **顶部多调度目录切换（Profiles）**：自动发现 `github200-google`、`github200-4c`、默认 `~/.codex`，支持一键新增/编辑/切换/删除自定义目录及快速初始化符合 Pirten 严格体检规范的隔离 `CODEX_HOME`。
2. **默认只读监控 + 显式操作确认**：打开即实时读取状态与外部已启动的 `watch`（识别 `runner_watch.lock`），不自动发请求；启动、安全暂停（绝不 `pkill`）、恢复派发、清熔断均需人工点击。
3. **实时 80 轮红线进度卡片**：按 `codex_relay_guard.py` 同口径实时统计本地 rollout 的 `用户X · 助手Y轮`，展示距离 `68` 轮交接线与 `80` 轮封顶线的余量及实时改动文件。
4. **清单管理与预检**：支持路径指定、粘贴/上传 JSON 写入并在落地前跑 `codex_task_runner.py validate` 标出 GPL / `.env` / 密钥问题。
5. **一键导出 Markdown 验收报告**：汇总已完成/失败/待回补/待派任务、每条轮数、耗时及各仓库 `git diff --stat`，落盘到对应调度目录并支持一键复制。
6. **密钥零明文原则**：插件配置文件与接口响应绝不存储或回显任何 API Key，仅通过环境变量名或只读桥接文件在内存注入子进程。
