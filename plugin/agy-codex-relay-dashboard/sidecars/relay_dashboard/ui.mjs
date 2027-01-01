/**
 * Single-page responsive dark-mode UI for Antigravity Aux Pane & standalone desktop browser.
 * Zero external CDN/framework dependencies.
 */

function escapeScriptJson(value) {
  return JSON.stringify(value)
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026');
}

export function renderDashboardHtml({ version = '1.0.0', mode = 'sidecar', uiToken = '', includePreload = true } = {}) {
  const boot = escapeScriptJson({ version, mode, uiToken });
  const preloadTag = includePreload ? '<script src="/preload.js"></script>' : '';
  return `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Codex 调度台 · Relay Dashboard</title>
${preloadTag}
<style>
  :root {
    --bg: #0d1117;
    --bg-elev: #161b22;
    --bg-card: #1b2230;
    --bg-input: #0f141c;
    --border: #2a3446;
    --border-strong: #3b4a63;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --ok: #3fb950;
    --ok-bg: rgba(63, 185, 80, 0.14);
    --warn: #d29922;
    --warn-bg: rgba(210, 153, 34, 0.16);
    --err: #f85149;
    --err-bg: rgba(248, 81, 73, 0.16);
    --info: #58a6ff;
    --info-bg: rgba(88, 166, 255, 0.14);
    --radius: 10px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 12px;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 13px;
    line-height: 1.45;
  }
  .shell {
    max-width: 1120px;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .card {
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 11px 12px;
  }
  .header-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    justify-content: space-between;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 8px;
    font-weight: 700;
    font-size: 14px;
    letter-spacing: 0.2px;
  }
  .dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--muted);
    flex-shrink: 0;
  }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px rgba(63, 185, 80, 0.65); }
  .dot.warn { background: var(--warn); box-shadow: 0 0 8px rgba(210, 153, 34, 0.65); }
  .dot.err { background: var(--err); box-shadow: 0 0 8px rgba(248, 81, 73, 0.7); }
  .profile-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    margin-top: 8px;
  }
  select, input[type="text"], input[type="number"], textarea {
    background: var(--bg-input);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 5px 8px;
    font-family: inherit;
    font-size: 12px;
    outline: none;
  }
  select:focus, input:focus, textarea:focus { border-color: var(--accent); }
  #profileSelect { flex: 1 1 200px; min-width: 150px; font-weight: 600; }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    font-family: var(--mono);
    border: 1px solid transparent;
    white-space: nowrap;
  }
  .pill.ok { color: var(--ok); background: var(--ok-bg); border-color: rgba(63,185,80,0.3); }
  .pill.warn { color: var(--warn); background: var(--warn-bg); border-color: rgba(210,153,34,0.35); }
  .pill.err { color: var(--err); background: var(--err-bg); border-color: rgba(248,81,73,0.35); }
  .pill.info { color: var(--info); background: var(--info-bg); border-color: rgba(88,166,255,0.3); }
  .pill.muted { color: var(--muted); background: rgba(139,148,158,0.12); border-color: rgba(139,148,158,0.25); }
  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    padding: 5px 10px;
    border-radius: 7px;
    border: 1px solid var(--border-strong);
    background: var(--bg-card);
    color: var(--text);
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.14s, border-color 0.14s, opacity 0.14s;
    white-space: nowrap;
  }
  .btn:hover:not(:disabled) { background: #263145; border-color: #53688a; }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn.primary:hover:not(:disabled) { background: var(--accent-hover); }
  .btn.ok { background: rgba(63,185,80,0.18); border-color: rgba(63,185,80,0.5); color: #7ee787; }
  .btn.warn { background: rgba(210,153,34,0.18); border-color: rgba(210,153,34,0.5); color: #f2cc60; }
  .btn.err { background: rgba(248,81,73,0.16); border-color: rgba(248,81,73,0.5); color: #ffa198; }
  .btn.sm { padding: 3px 8px; font-size: 11px; }
  .meta-line {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
    margin-top: 8px;
    color: var(--muted);
    font-size: 11px;
  }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
  }
  .kpi {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
  }
  .kpi-label { font-size: 11px; color: var(--muted); }
  .kpi-val { font-size: 18px; font-weight: 700; font-family: var(--mono); margin-top: 2px; }
  .param-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(105px, 1fr));
    gap: 8px;
    align-items: end;
  }
  .field { display: flex; flex-direction: column; gap: 3px; }
  .field label { font-size: 11px; color: var(--muted); }
  .field input[type="number"], .field input[type="text"] { width: 100%; }
  .check-row {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    color: var(--text);
    padding: 4px 2px;
    cursor: pointer;
  }
  .actions-row {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 10px;
  }
  .section-title {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 12px;
    font-weight: 700;
    color: #c9d1d9;
    margin-bottom: 8px;
  }
  .worker-list { display: flex; flex-direction: column; gap: 8px; }
  .worker-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 9px 10px;
  }
  .worker-card.active { border-color: rgba(88, 166, 255, 0.48); }
  .worker-top {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }
  .worker-id { font-weight: 700; font-family: var(--mono); font-size: 12px; word-break: break-all; }
  .progress-wrap { margin-top: 7px; }
  .progress-meta {
    display: flex;
    justify-content: space-between;
    font-size: 11px;
    color: var(--muted);
    margin-bottom: 3px;
    font-family: var(--mono);
  }
  .progress-track {
    position: relative;
    height: 7px;
    border-radius: 999px;
    background: #0d1117;
    overflow: hidden;
    border: 1px solid #243043;
  }
  .progress-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 0.25s ease;
    background: linear-gradient(90deg, #3b82f6, #3fb950);
  }
  .progress-fill.warn { background: linear-gradient(90deg, #d29922, #f0883e); }
  .progress-fill.err { background: #f85149; }
  .progress-mark {
    position: absolute;
    left: 85%;
    top: 0;
    bottom: 0;
    width: 1.5px;
    background: rgba(248, 81, 73, 0.75);
  }
  .worker-summary {
    margin-top: 6px;
    font-size: 11.5px;
    color: #b1bac4;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .worker-sub {
    margin-top: 5px;
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    font-size: 11px;
    color: var(--muted);
    font-family: var(--mono);
  }
  .tabs {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    border-bottom: 1px solid var(--border);
    padding-bottom: 8px;
    margin-bottom: 8px;
  }
  .tab {
    padding: 4px 10px;
    border-radius: 6px;
    font-size: 12px;
    font-weight: 600;
    color: var(--muted);
    background: transparent;
    border: 1px solid transparent;
    cursor: pointer;
  }
  .tab.active {
    color: var(--text);
    background: var(--bg-card);
    border-color: var(--border-strong);
  }
  .compact-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    padding: 6px 8px;
    border-radius: 6px;
    background: rgba(13, 17, 23, 0.55);
    border: 1px solid rgba(42, 52, 70, 0.65);
    font-size: 12px;
  }
  .empty {
    color: var(--muted);
    text-align: center;
    padding: 16px 8px;
    font-size: 12px;
  }
  .toast {
    position: fixed;
    right: 12px;
    bottom: 12px;
    max-width: 340px;
    background: #1f2937;
    border: 1px solid var(--border-strong);
    color: var(--text);
    padding: 8px 12px;
    border-radius: 8px;
    font-size: 12px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45);
    z-index: 99;
    display: none;
  }
  .toast.show { display: block; }
  .toast.ok { border-color: rgba(63,185,80,0.6); }
  .toast.err { border-color: rgba(248,81,73,0.65); }
  pre.code-box {
    background: #090d12;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 9px;
    font-family: var(--mono);
    font-size: 11px;
    color: #c9d1d9;
    overflow: auto;
    max-height: 280px;
    white-space: pre-wrap;
    word-break: break-word;
    margin: 8px 0 0;
  }
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(0,0,0,0.68);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 12px;
    z-index: 90;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: 100%;
    max-width: 480px;
    background: var(--bg-elev);
    border: 1px solid var(--border-strong);
    border-radius: 12px;
    padding: 14px;
    display: flex;
    flex-direction: column;
    gap: 9px;
    max-height: 90vh;
    overflow: auto;
  }
  .modal-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-weight: 700;
    font-size: 14px;
  }
  .tag-list { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }
  @media (max-width: 460px) {
    body { padding: 8px; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
</style>
</head>
<body>
<div class="shell">
  <div class="card">
    <div class="header-row">
      <div class="brand">
        <span id="healthDot" class="dot"></span>
        <span>Codex 调度台</span>
        <span id="modeBadge" class="pill muted">v${version}</span>
      </div>
      <div style="display:flex;gap:5px;align-items:center;">
        <span id="breakerPill" class="pill ok">OPEN</span>
        <button class="btn sm" id="btnRefresh" title="立即刷新">↻</button>
      </div>
    </div>

    <div class="profile-bar">
      <select id="profileSelect" aria-label="切换调度目录"></select>
      <button class="btn sm" id="btnAddProfile">+ 目录</button>
      <button class="btn sm" id="btnEditProfile">编辑</button>
    </div>

    <div class="meta-line">
      <span id="acctPill" class="pill info">acct: -</span>
      <span id="watchPill" class="pill muted">巡检未启动</span>
      <span id="pausePill" class="pill warn" style="display:none;">已暂停派发</span>
      <span id="updatedAt" style="margin-left:auto;">--:--:--</span>
    </div>
  </div>

  <div class="kpi-grid">
    <div class="kpi">
      <div class="kpi-label">运行中 / 上限</div>
      <div class="kpi-val" id="kpiActive">0 / 2</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">已完成</div>
      <div class="kpi-val" id="kpiDone" style="color:var(--ok);">0</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">待回补</div>
      <div class="kpi-val" id="kpiResume" style="color:var(--warn);">0</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">待派清单</div>
      <div class="kpi-val" id="kpiPending" style="color:var(--info);">0</div>
    </div>
  </div>

  <div class="card">
    <div class="section-title">
      <span>调度参数与启停控制</span>
      <span style="font-weight:400;color:var(--muted);font-size:11px;">默认只读 · 零强杀进程</span>
    </div>
    <div class="param-grid">
      <div class="field">
        <label for="inConc">并发上限</label>
        <input id="inConc" type="number" min="1" max="20" value="2" />
      </div>
      <div class="field">
        <label for="inRounds">早停轮数</label>
        <input id="inRounds" type="number" min="15" max="75" value="20" />
      </div>
      <div class="field">
        <label for="inInterval">巡检间隔(秒)</label>
        <input id="inInterval" type="number" min="5" max="600" value="30" />
      </div>
      <div class="field">
        <label for="inMaxNew">本批条数(0=全)</label>
        <input id="inMaxNew" type="number" min="0" max="999" value="0" />
      </div>
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-top:6px;">
      <label class="check-row">
        <input id="inStopIdle" type="checkbox" checked />
        <span>跑完自动退出（--stop-when-idle）</span>
      </label>
      <button class="btn sm" id="btnSaveParams">保存参数</button>
    </div>
    <div class="actions-row">
      <button class="btn primary" id="btnStartWatch">▶ 启动 Watch</button>
      <button class="btn warn" id="btnPause">⏸ 安全暂停</button>
      <button class="btn ok" id="btnResume">▶ 恢复派发</button>
      <button class="btn" id="btnStopWatch">■ 停巡检</button>
      <button class="btn err" id="btnResetBreaker">↻ 清熔断</button>
      <button class="btn" id="btnExportReport">📄 验收报告</button>
    </div>
  </div>

  <div class="card">
    <div class="section-title">
      <span id="activeTitle">运行中任务 (0)</span>
      <span style="font-weight:400;color:var(--muted);font-size:11px;">68 轮交接线 · 80 轮封顶</span>
    </div>
    <div id="activeList" class="worker-list">
      <div class="empty">当前没有运行中的 Codex 任务</div>
    </div>
  </div>

  <div class="card">
    <div class="tabs">
      <button class="tab active" data-tab="done">已完成 (<span id="tabDoneCnt">0</span>)</button>
      <button class="tab" data-tab="issues">回补 / 异常 (<span id="tabFailCnt">0</span>)</button>
      <button class="tab" data-tab="manifest">清单预检</button>
      <button class="tab" data-tab="report">体检与报告</button>
    </div>

    <div id="pane-done" class="worker-list"></div>

    <div id="pane-issues" class="worker-list" style="display:none;"></div>

    <div id="pane-manifest" style="display:none;">
      <div class="field">
        <label for="inTasksPath">当前清单文件路径 (tasks.json)</label>
        <div style="display:flex;gap:6px;">
          <input id="inTasksPath" type="text" placeholder="例如 C:\\...\\tasks_queue.json" style="flex:1;" />
          <button class="btn sm" id="btnValidatePath">预检</button>
        </div>
      </div>
      <div class="field" style="margin-top:8px;">
        <label for="inTasksJson">粘贴或拖入导入新的 tasks.json（先预检通过再保存，严防 GPL / 密钥）</label>
        <textarea id="inTasksJson" rows="5" placeholder='{"tasks":[{"id":"t1","cwd":"...","turns":["..."]}]}'></textarea>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;">
        <label class="btn sm" style="cursor:pointer;">
          选择本地 JSON 文件
          <input id="inTasksFile" type="file" accept=".json,application/json" style="display:none;" />
        </label>
        <button class="btn sm primary" id="btnImportValidate">预检并导入保存</button>
      </div>
      <div id="validateOutput"></div>
      <div style="margin-top:10px;">
        <div class="kpi-label">待派任务预览（前 10 条）</div>
        <div id="pendingPreview" class="tag-list"></div>
      </div>
    </div>

    <div id="pane-report" style="display:none;">
      <div style="display:flex;flex-wrap:wrap;gap:6px;">
        <button class="btn sm" id="btnRunDoctor">🩺 运行配置体检 (doctor)</button>
        <button class="btn sm primary" id="btnGenReport">📄 生成并保存验收报告</button>
        <button class="btn sm" id="btnCopyReport" style="display:none;">复制报告</button>
      </div>
      <div id="doctorBox"></div>
      <div id="reportBox"></div>
    </div>
  </div>
</div>

<div id="profileModal" class="modal-backdrop">
  <div class="modal">
    <div class="modal-head">
      <span id="modalTitle">新增调度目录</span>
      <button class="btn sm" id="btnCloseModal">✕</button>
    </div>
    <div class="field">
      <label for="mLabel">显示名称</label>
      <input id="mLabel" type="text" placeholder="例如：谷歌账号调度 / 新测试目录" />
    </div>
    <div class="field">
      <label for="mId">目录标识 ID（英文/数字/短横线）</label>
      <input id="mId" type="text" placeholder="例如：github200-new" />
    </div>
    <div class="field">
      <label for="mHome">CODEX_HOME 目录路径</label>
      <input id="mHome" type="text" placeholder="例如：C:\\Users\\...\\my_runner\\.codex_home" />
    </div>
    <div class="field">
      <label for="mTasks">tasks.json 清单路径（可选）</label>
      <input id="mTasks" type="text" placeholder="例如：C:\\Users\\...\\my_runner\\tasks.json" />
    </div>
    <div class="field">
      <label for="mEnvKey">环境变量名 env_key（如 PIRTEN_API_KEY，不填则用目录原有配置）</label>
      <input id="mEnvKey" type="text" placeholder="PIRTEN_API_KEY" />
    </div>
    <div class="field">
      <label for="mKeySrc">可选：只读密钥桥接 JSON 路径（仅内存注入，绝不落盘明文）</label>
      <input id="mKeySrc" type="text" placeholder="例如：...\\CodexRelayVoiceBridge\\bridge-config.json" />
    </div>
    <label class="check-row" id="mInitRow">
      <input id="mInitDir" type="checkbox" checked />
      <span>目录不存在时按 Pirten 严格模板自动初始化 config.toml + AGENTS.md</span>
    </label>
    <div style="display:flex;justify-content:space-between;gap:8px;margin-top:4px;">
      <button class="btn err sm" id="btnDeleteProfile" style="display:none;">删除此项</button>
      <div style="display:flex;gap:6px;margin-left:auto;">
        <button class="btn sm" id="btnCancelModal">取消</button>
        <button class="btn primary sm" id="btnSaveModal">保存并切换</button>
      </div>
    </div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
const BOOT = ${boot};
const urlToken = new URLSearchParams(location.search).get('token') || '';
const TOKEN = urlToken || BOOT.uiToken || '';

let profilesState = { activeProfileId: '', profiles: [] };
let currentData = null;
let currentTab = 'done';
let editingProfileId = null;
let lastReportMd = '';
let paramsDirty = false;
let toastTimer = null;
let sseSource = null;
let sseConnected = false;
let fallbackTimer = null;
let lastActiveHtml = '';
let lastDoneHtml = '';
let lastIssuesHtml = '';
let lastPreviewHtml = '';

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));
}

function showToast(msg, kind = 'ok') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast show ' + kind;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 4200);
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (TOKEN) headers['x-sidecar-token'] = TOKEN;
  if (opts.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
  const res = await fetch(path, { ...opts, headers });
  if (res.status === 401 && BOOT.mode === 'standalone' && !urlToken) {
    const up = document.getElementById('updatedAt');
    if (up) up.textContent = '⚠ 服务已重启，正在自动刷新...';
    const lastReload = Number(sessionStorage.getItem('relay_dash_401_reload') || 0);
    if (Date.now() - lastReload > 4000) {
      sessionStorage.setItem('relay_dash_401_reload', String(Date.now()));
      setTimeout(() => location.reload(), 250);
    }
    throw new Error('面板服务已重启，正在自动刷新页面');
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ('请求失败 HTTP ' + res.status));
  return data;
}

function fmtDur(sec) {
  const s = Math.max(0, Number(sec || 0));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m + 'm' + (r < 10 ? '0' : '') + r + 's';
}

function roundClass(u, a) {
  if (a >= 80) return 'err';
  if (a >= 68) return 'warn';
  if (u >= 2 && a >= 15) return 'ok';
  return 'info';
}

function renderProfilesDropdown() {
  const sel = document.getElementById('profileSelect');
  sel.innerHTML = profilesState.profiles.map(p =>
    '<option value="' + esc(p.id) + '"' + (p.id === profilesState.activeProfileId ? ' selected' : '') + '>' + esc(p.label) + '</option>'
  ).join('');
}

function syncParamInputs(profile) {
  if (!profile || paramsDirty) return;
  document.getElementById('inConc').value = profile.maxConcurrency ?? 2;
  document.getElementById('inRounds').value = profile.maxTargetRounds ?? 20;
  document.getElementById('inInterval').value = profile.intervalSec ?? 30;
  document.getElementById('inMaxNew').value = profile.maxNewTasks ?? 0;
  document.getElementById('inStopIdle').checked = profile.stopWhenIdle !== false;
  document.getElementById('inTasksPath').value = profile.tasksPath || '';
}

function renderState(data) {
  currentData = data;
  syncParamInputs(data.profile);

  const brk = data.breaker || {};
  const brkState = brk.state || 'OPEN';
  const brkPill = document.getElementById('breakerPill');
  const dot = document.getElementById('healthDot');
  if (brkState === 'HALT_403') {
    brkPill.className = 'pill err';
    brkPill.textContent = 'HALT_403 硬停机';
    dot.className = 'dot err';
  } else if (brkState === 'COOLDOWN_429') {
    const rem = Math.max(0, Math.ceil((Number(brk.cooldown_until || 0) - Date.now() / 1000)));
    brkPill.className = 'pill warn';
    brkPill.textContent = '429 冷却 ' + rem + 's';
    dot.className = 'dot warn';
  } else {
    brkPill.className = 'pill ok';
    brkPill.textContent = 'OPEN 正常';
    dot.className = 'dot ok';
  }

  document.getElementById('acctPill').textContent = 'acct: ' + (data.account?.account_id || '-');
  const wp = document.getElementById('watchPill');
  if (data.watchLock?.running) {
    wp.className = 'pill ok';
    wp.textContent = '巡检运行中 PID ' + data.watchLock.pid;
  } else {
    wp.className = 'pill muted';
    wp.textContent = '巡检未启动';
  }
  const pp = document.getElementById('pausePill');
  pp.style.display = data.paused ? 'inline-flex' : 'none';
  const streamTag = sseConnected ? '⚡ 实时流 ' : '更新 ';
  document.getElementById('updatedAt').textContent = streamTag + (data.fetchedStr || '') + (typeof data.latencyMs === 'number' ? ' · ' + data.latencyMs + 'ms' : '');

  document.getElementById('kpiActive').textContent = data.counts.active + ' / ' + data.effectiveMaxConcurrency;
  document.getElementById('kpiDone').textContent = data.counts.done;
  document.getElementById('kpiResume').textContent = data.resumeOverview?.eligible_now || 0;
  document.getElementById('kpiPending').textContent = data.manifest?.pending_count || 0;
  document.getElementById('tabDoneCnt').textContent = data.counts.done;
  document.getElementById('tabFailCnt').textContent = data.counts.failed + (data.resumeOverview?.eligible_now || 0);

  document.getElementById('btnStartWatch').disabled = Boolean(data.watchLock?.running);
  document.getElementById('btnPause').disabled = Boolean(data.paused);
  document.getElementById('btnResume').disabled = !data.paused;

  // Active workers (diff-guard to avoid DOM flicker)
  document.getElementById('activeTitle').textContent = '运行中任务 (' + data.activeWorkers.length + ')';
  const activeEl = document.getElementById('activeList');
  let nextActiveHtml;
  if (data.activeWorkers.length === 0) {
    nextActiveHtml = '<div class="empty">' + (data.homeExists ? '当前没有运行中的 Codex 任务' : '该 CODEX_HOME 目录尚未初始化，可点击“编辑”初始化') + '</div>';
  } else {
    nextActiveHtml = data.activeWorkers.map(w => {
      const pct = Math.min(100, Math.round((w.assistantRounds / 80) * 100));
      const rc = roundClass(w.userTurns, w.assistantRounds);
      const barCls = w.assistantRounds >= 80 ? 'err' : (w.assistantRounds >= 68 ? 'warn' : '');
      const ctxK = w.lastInputTokens > 0 ? Math.round(w.lastInputTokens / 1000) + 'K' : '-';
      return '<div class="worker-card active">' +
        '<div class="worker-top">' +
          '<span class="worker-id">' + esc(w.id) + '</span>' +
          '<span class="pill ' + rc + '">用户' + w.userTurns + ' · 助手' + w.assistantRounds + '轮</span>' +
        '</div>' +
        '<div class="progress-wrap">' +
          '<div class="progress-meta">' +
            '<span>距68交接线余 ' + w.remainingTo68 + ' · 距80封顶余 ' + w.remainingTo80 + '</span>' +
            '<span>' + pct + '% · 上下文 ' + ctxK + '</span>' +
          '</div>' +
          '<div class="progress-track"><div class="progress-fill ' + barCls + '" style="width:' + pct + '%"></div><div class="progress-mark" title="68轮交接线"></div></div>' +
        '</div>' +
        (w.summary ? '<div class="worker-summary">' + esc(w.summary) + '</div>' : '') +
        '<div class="worker-sub">' +
          '<span>PID ' + (w.codexPid || '-') + '</span>' +
          '<span>耗时 ' + fmtDur(w.durationSec) + '</span>' +
          '<span>改文件 ' + w.touchedFilesCount + '</span>' +
          (w.model ? '<span>' + esc(w.model) + '</span>' : '') +
        '</div>' +
      '</div>';
    }).join('');
  }
  if (nextActiveHtml !== lastActiveHtml) {
    lastActiveHtml = nextActiveHtml;
    activeEl.innerHTML = nextActiveHtml;
  }

  // Done workers
  const doneEl = document.getElementById('pane-done');
  let nextDoneHtml;
  if (data.doneWorkers.length === 0) {
    nextDoneHtml = '<div class="empty">暂无已完成记录</div>';
  } else {
    nextDoneHtml = data.doneWorkers.map(w => {
      const rc = roundClass(w.userTurns, w.assistantRounds);
      return '<div class="compact-row">' +
        '<div style="min-width:0;flex:1;">' +
          '<span style="font-weight:600;font-family:var(--mono);">' + esc(w.id) + '</span>' +
          '<span style="color:var(--muted);font-size:11px;margin-left:6px;">' + esc(w.finishedStr || '') + '</span>' +
        '</div>' +
        '<div style="display:flex;gap:5px;align-items:center;">' +
          '<span class="pill ' + rc + '">用户' + w.userTurns + ' · 助手' + w.assistantRounds + '轮</span>' +
          '<span class="pill muted">' + esc(w.earlyStopReason || 'done') + '</span>' +
        '</div>' +
      '</div>';
    }).join('');
  }
  if (nextDoneHtml !== lastDoneHtml) {
    lastDoneHtml = nextDoneHtml;
    doneEl.innerHTML = nextDoneHtml;
  }

  // Issues & resume
  const issEl = document.getElementById('pane-issues');
  const issParts = [];
  if (data.resumeOverview && (data.resumeOverview.candidates_total > 0 || data.resumeOverview.eligible_now > 0)) {
    issParts.push('<div class="compact-row"><span>24h 回补队列：可立刻回补 <b>' + data.resumeOverview.eligible_now + '</b> / 总候选 ' + data.resumeOverview.candidates_total + '</span><span class="pill warn">优先抢槽</span></div>');
  }
  if (data.breaker?.last_reason && data.breaker.state !== 'OPEN') {
    issParts.push('<div class="compact-row"><span style="color:#ffa198;">熔断原因：' + esc(data.breaker.last_reason) + '</span></div>');
  }
  for (const w of data.failedWorkers) {
    issParts.push('<div class="compact-row">' +
      '<div><span style="font-family:var(--mono);font-weight:600;">' + esc(w.id) + '</span> <span style="color:var(--muted);font-size:11px;">' + esc(w.finishedStr || w.startedStr) + '</span></div>' +
      '<div style="display:flex;gap:5px;"><span class="pill err">' + esc(w.errorKind || w.status) + '</span><span class="pill muted">用' + w.userTurns + '·助' + w.assistantRounds + '</span></div>' +
    '</div>');
  }
  const nextIssuesHtml = issParts.length ? issParts.join('') : '<div class="empty">当前无待回补或异常失败记录</div>';
  if (nextIssuesHtml !== lastIssuesHtml) {
    lastIssuesHtml = nextIssuesHtml;
    issEl.innerHTML = nextIssuesHtml;
  }

  // Pending preview
  const prevEl = document.getElementById('pendingPreview');
  const previews = data.manifest?.pending_preview || [];
  const nextPreviewHtml = previews.length
    ? previews.map(id => '<span class="pill muted">' + esc(id) + '</span>').join('')
    : '<span style="color:var(--muted);font-size:11px;">暂无待派任务</span>';
  if (nextPreviewHtml !== lastPreviewHtml) {
    lastPreviewHtml = nextPreviewHtml;
    prevEl.innerHTML = nextPreviewHtml;
  }
}

let pollInFlight = false;

async function pollState({ force = false } = {}) {
  if (pollInFlight && !force) return;
  if (!profilesState.activeProfileId) return;
  pollInFlight = true;
  try {
    const sRes = await api('/api/state?profileId=' + encodeURIComponent(profilesState.activeProfileId) + (force ? '&force=1' : ''));
    renderState(sRes);
  } catch (err) {
    if (force) showToast(err.message, 'err');
  } finally {
    pollInFlight = false;
  }
}

function stopFallbackPoll() {
  if (fallbackTimer) {
    clearInterval(fallbackTimer);
    fallbackTimer = null;
  }
}

function startFallbackPoll() {
  if (fallbackTimer) return;
  fallbackTimer = setInterval(() => {
    if (!document.hidden && !sseConnected) pollState();
  }, 1500);
}

function connectStream(profileId) {
  if (sseSource) {
    try { sseSource.close(); } catch {}
    sseSource = null;
  }
  sseConnected = false;
  if (!profileId || typeof EventSource === 'undefined') {
    startFallbackPoll();
    return;
  }
  const streamUrl = '/api/stream?profileId=' + encodeURIComponent(profileId) + (TOKEN ? '&token=' + encodeURIComponent(TOKEN) : '');
  const es = new EventSource(streamUrl);
  sseSource = es;
  es.onopen = () => {
    sseConnected = true;
    stopFallbackPoll();
  };
  es.addEventListener('state', (ev) => {
    sseConnected = true;
    stopFallbackPoll();
    try {
      renderState(JSON.parse(ev.data));
    } catch {}
  });
  es.onerror = () => {
    sseConnected = false;
    const up = document.getElementById('updatedAt');
    if (up) up.textContent = '⚠ 实时流断开，重连中...';
    startFallbackPoll();
    void pollState();
  };
}

async function refreshAll({ force = false, reconnect = false } = {}) {
  try {
    const pRes = await api('/api/profiles');
    const prevId = profilesState.activeProfileId;
    profilesState = pRes;
    renderProfilesDropdown();
    if (reconnect || !sseSource || prevId !== profilesState.activeProfileId) {
      connectStream(profilesState.activeProfileId);
    }
    if (force) await pollState({ force: true });
  } catch (err) {
    showToast(err.message, 'err');
  }
}

async function saveCurrentParams() {
  const cur = profilesState.profiles.find(p => p.id === profilesState.activeProfileId);
  if (!cur) return;
  const updated = {
    ...cur,
    maxConcurrency: Number(document.getElementById('inConc').value || 2),
    maxTargetRounds: Number(document.getElementById('inRounds').value || 20),
    intervalSec: Number(document.getElementById('inInterval').value || 30),
    maxNewTasks: Number(document.getElementById('inMaxNew').value || 0),
    stopWhenIdle: document.getElementById('inStopIdle').checked,
    tasksPath: document.getElementById('inTasksPath').value.trim(),
  };
  const res = await api('/api/profiles', { method: 'POST', body: JSON.stringify({ profile: updated, setActive: true }) });
  paramsDirty = false;
  showToast(res?.watchReload?.reloaded ? (res.watchReload.message || '参数已保存并热重载巡检进程') : '调度参数已保存');
  await refreshAll({ force: true });
}

// Tabs
document.querySelectorAll('.tab').forEach(btn => {
  btn.addEventListener('click', () => {
    currentTab = btn.dataset.tab;
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === currentTab));
    ['done', 'issues', 'manifest', 'report'].forEach(k => {
      document.getElementById('pane-' + k).style.display = k === currentTab ? '' : 'none';
    });
  });
});

['inConc', 'inRounds', 'inInterval', 'inMaxNew', 'inStopIdle', 'inTasksPath'].forEach(id => {
  document.getElementById(id).addEventListener('input', () => { paramsDirty = true; });
  document.getElementById(id).addEventListener('change', () => { paramsDirty = true; });
});

document.getElementById('profileSelect').addEventListener('change', async (e) => {
  paramsDirty = false;
  try {
    await api('/api/profiles/active', { method: 'POST', body: JSON.stringify({ profileId: e.target.value }) });
    await refreshAll({ force: true });
    showToast('已切换调度目录');
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnRefresh').addEventListener('click', () => refreshAll({ force: true }));
document.getElementById('btnSaveParams').addEventListener('click', saveCurrentParams);

document.getElementById('btnStartWatch').addEventListener('click', async () => {
  try {
    if (paramsDirty) await saveCurrentParams();
    const res = await api('/api/watch/start', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    showToast(res.message || '已启动 Watch');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnPause').addEventListener('click', async () => {
  try {
    await api('/api/watch/pause', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    showToast('已安全暂停新派发（在跑任务不受影响）');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnResume').addEventListener('click', async () => {
  try {
    await api('/api/watch/resume-dispatch', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    showToast('已恢复新任务派发');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnStopWatch').addEventListener('click', async () => {
  try {
    const res = await api('/api/watch/stop-graceful', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    showToast(res.message || '已处理停止请求');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnResetBreaker').addEventListener('click', async () => {
  try {
    await api('/api/breaker/reset', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    showToast('熔断器已重置为 OPEN');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

async function generateReport(switchTab = true) {
  try {
    if (switchTab) document.querySelector('.tab[data-tab="report"]').click();
    const res = await api('/api/report/export', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    lastReportMd = res.markdown || '';
    document.getElementById('btnCopyReport').style.display = lastReportMd ? '' : 'none';
    document.getElementById('reportBox').innerHTML =
      '<div class="meta-line">已保存到：<code>' + esc(res.path) + '</code></div>' +
      '<pre class="code-box">' + esc(lastReportMd) + '</pre>';
    showToast('验收报告已导出：' + res.filename);
  } catch (err) { showToast(err.message, 'err'); }
}

document.getElementById('btnExportReport').addEventListener('click', () => generateReport(true));
document.getElementById('btnGenReport').addEventListener('click', () => generateReport(false));
document.getElementById('btnCopyReport').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(lastReportMd);
    showToast('报告 Markdown 已复制到剪贴板');
  } catch { showToast('复制失败，请手动选中下方文本框复制', 'err'); }
});

document.getElementById('btnRunDoctor').addEventListener('click', async () => {
  try {
    const res = await api('/api/doctor', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    const d = res.result || {};
    const errs = (d.errors || []).map(x => '❌ ' + x.message);
    const warns = (d.warnings || []).map(x => '⚠️ ' + x.message);
    const infos = (d.info || []).map(x => 'ℹ️ ' + x.message);
    document.getElementById('doctorBox').innerHTML =
      '<pre class="code-box">' + esc([
        '体检结果：' + (d.ok ? '通过' : '发现错误') + '（错误 ' + (d.error_count || 0) + ' / 警告 ' + (d.warning_count || 0) + '）',
        ...errs, ...warns, ...infos,
      ].join('\\n')) + '</pre>';
    showToast('配置体检完成');
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('inTasksFile').addEventListener('change', async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  document.getElementById('inTasksJson').value = await file.text();
  showToast('已载入文件 ' + file.name + '，点击“预检并导入保存”生效');
});

function renderValidateResult(res) {
  const d = res.result || {};
  const lines = [
    '预检结果：' + (res.ok ? '✅ 通过' : '❌ 存在问题') + ' | 有效任务：' + (d.valid_count ?? 0) + ' | 问题数：' + (d.issue_count ?? 0),
  ];
  if (res.savedPath) lines.push('已写入：' + res.savedPath);
  for (const iss of (d.issues || []).slice(0, 12)) {
    lines.push(' - [' + (iss.task || iss.id || iss.index || '?') + (iss.code ? ':' + iss.code : '') + '] ' + (iss.message || iss.reason || JSON.stringify(iss)));
  }
  document.getElementById('validateOutput').innerHTML = '<pre class="code-box">' + esc(lines.join('\\n')) + '</pre>';
}

document.getElementById('btnValidatePath').addEventListener('click', async () => {
  try {
    if (paramsDirty) await saveCurrentParams();
    const res = await api('/api/tasks/validate', { method: 'POST', body: JSON.stringify({ profileId: profilesState.activeProfileId }) });
    renderValidateResult(res);
    showToast(res.ok ? '任务清单预检通过' : '清单存在预检问题', res.ok ? 'ok' : 'err');
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnImportValidate').addEventListener('click', async () => {
  try {
    const rawJson = document.getElementById('inTasksJson').value.trim();
    if (!rawJson) throw new Error('请先选择 JSON 文件或粘贴任务清单内容');
    const saveToPath = document.getElementById('inTasksPath').value.trim();
    const res = await api('/api/tasks/validate', {
      method: 'POST',
      body: JSON.stringify({ profileId: profilesState.activeProfileId, rawJson, saveToPath }),
    });
    renderValidateResult(res);
    if (res.ok) {
      if (res.savedPath) document.getElementById('inTasksPath').value = res.savedPath;
      showToast('预检通过并已保存清单');
      await refreshAll({ force: true });
    } else {
      showToast('预检未通过，未覆盖现有清单', 'err');
    }
  } catch (err) { showToast(err.message, 'err'); }
});

// Profile modal
function openModal(profile = null) {
  editingProfileId = profile ? profile.id : null;
  document.getElementById('modalTitle').textContent = profile ? '编辑调度目录' : '新增调度目录';
  document.getElementById('mLabel').value = profile?.label || '';
  document.getElementById('mId').value = profile?.id || '';
  document.getElementById('mId').disabled = Boolean(profile);
  document.getElementById('mHome').value = profile?.codexHome || '';
  document.getElementById('mTasks').value = profile?.tasksPath || '';
  document.getElementById('mEnvKey').value = profile?.envKeyName || '';
  document.getElementById('mKeySrc').value = profile?.keySourceFile || '';
  document.getElementById('mInitDir').checked = !profile;
  document.getElementById('btnDeleteProfile').style.display = (profile && profilesState.profiles.length > 1) ? '' : 'none';
  document.getElementById('profileModal').classList.add('open');
}
function closeModal() {
  document.getElementById('profileModal').classList.remove('open');
}

document.getElementById('btnAddProfile').addEventListener('click', () => openModal(null));
document.getElementById('btnEditProfile').addEventListener('click', () => {
  const cur = profilesState.profiles.find(p => p.id === profilesState.activeProfileId);
  openModal(cur || null);
});
document.getElementById('btnCloseModal').addEventListener('click', closeModal);
document.getElementById('btnCancelModal').addEventListener('click', closeModal);

document.getElementById('btnSaveModal').addEventListener('click', async () => {
  try {
    const existing = editingProfileId ? profilesState.profiles.find(p => p.id === editingProfileId) : null;
    const profile = {
      ...(existing || {}),
      id: document.getElementById('mId').value.trim() || undefined,
      label: document.getElementById('mLabel').value.trim(),
      codexHome: document.getElementById('mHome').value.trim(),
      tasksPath: document.getElementById('mTasks').value.trim(),
      envKeyName: document.getElementById('mEnvKey').value.trim(),
      keySourceFile: document.getElementById('mKeySrc').value.trim(),
    };
    await api('/api/profiles', {
      method: 'POST',
      body: JSON.stringify({ profile, setActive: true, initDir: document.getElementById('mInitDir').checked }),
    });
    paramsDirty = false;
    closeModal();
    showToast('目录配置已保存');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('btnDeleteProfile').addEventListener('click', async () => {
  if (!editingProfileId) return;
  try {
    await api('/api/profiles/' + encodeURIComponent(editingProfileId), { method: 'DELETE' });
    paramsDirty = false;
    closeModal();
    showToast('已移除目录配置（未删除磁盘文件）');
    await refreshAll({ force: true });
  } catch (err) { showToast(err.message, 'err'); }
});

document.getElementById('modeBadge').textContent = (BOOT.mode === 'sidecar' ? '侧栏 · v' : 'Web · v') + BOOT.version;

refreshAll({ force: false, reconnect: true });
</script>
</body>
</html>`;
}
