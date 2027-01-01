/**
 * Backend bridge wrapping codex_task_runner.py & codex_relay_guard.py.
 * Strictly zero plaintext secret persistence or logging, zero pkill of Codex workers.
 */
import { execFile, execFileSync, spawn } from 'node:child_process';
import { copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { invalidateDirIndex, maskSecrets, scanCodexHomeRollouts } from './rollout_inspector.mjs';

const THIS_DIR = dirname(fileURLToPath(import.meta.url));
const slowStatusCache = new Map(); // profileId -> { at, promise, data, error }
const workerFileCache = new Map(); // filePath -> { size, mtimeMs, data }
const gitDiffCache = new Map(); // cwd -> { at, pending, list }
const manifestFileCache = new Map(); // tasksPath -> { size, mtimeMs, tasks }

export function locateRepoScripts(env = process.env) {
  const candidates = [
    env.CODEX_RELAY_SCRIPTS_DIR && resolve(env.CODEX_RELAY_SCRIPTS_DIR),
    resolve(THIS_DIR, '..', '..', '..', '..', 'scripts'),
    join(env.ANTIGRAVITY_APP_DATA_DIR || join(homedir(), '.gemini', 'antigravity'), 'scratch', 'antigravity-codex-subagent-guide', 'scripts'),
  ].filter(Boolean);

  for (const dir of candidates) {
    const runner = join(dir, 'codex_task_runner.py');
    const guard = join(dir, 'codex_relay_guard.py');
    if (existsSync(runner) && existsSync(guard)) {
      return {
        scriptsDir: dir,
        repoRoot: dirname(dir),
        runnerPath: runner,
        guardPath: guard,
        agentsTemplate: join(dirname(dir), 'templates', 'AGENTS.pirten.md'),
      };
    }
  }
  throw new Error('未找到 codex_task_runner.py / codex_relay_guard.py，请检查 CODEX_RELAY_SCRIPTS_DIR 或仓库路径');
}

export function locatePythonBin(env = process.env) {
  if (env.RELAY_DASHBOARD_PYTHON && existsSync(env.RELAY_DASHBOARD_PYTHON)) {
    return env.RELAY_DASHBOARD_PYTHON;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

export function locateCodexBin(env = process.env) {
  if (env.CODEX_BIN && existsSync(env.CODEX_BIN)) return env.CODEX_BIN;
  if (process.platform === 'win32') {
    const localAppData = env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local');
    const binRoot = join(localAppData, 'OpenAI', 'Codex', 'bin');
    if (existsSync(binRoot)) {
      try {
        const dirs = readdirSync(binRoot)
          .map(name => join(binRoot, name, 'codex.exe'))
          .filter(p => existsSync(p));
        if (dirs.length > 0) {
          dirs.sort((a, b) => statSync(b).mtimeMs - statSync(a).mtimeMs);
          return dirs[0];
        }
      } catch {}
    }
    const winApps = 'C:\\Program Files\\WindowsApps';
    if (existsSync(winApps)) {
      try {
        const dirs = readdirSync(winApps)
          .filter(n => n.startsWith('OpenAI.Codex_'))
          .map(n => join(winApps, n, 'app', 'resources', 'codex.exe'))
          .filter(p => existsSync(p));
        if (dirs.length > 0) return dirs[0];
      } catch {}
    }
  }
  return '';
}

/**
 * Build child process env injecting envKeyName from keySourceFile purely in memory (never written/logged).
 */
export function buildChildEnv(profile, baseEnv = process.env) {
  const env = { ...baseEnv, PYTHONUTF8: '1' };
  const keyName = String(profile?.envKeyName || '').trim();
  const srcFile = String(profile?.keySourceFile || '').trim();
  if (keyName && !env[keyName] && srcFile && existsSync(srcFile)) {
    try {
      const parsed = JSON.parse(readFileSync(srcFile, 'utf8'));
      const val = String(parsed?.apiKey || parsed?.[keyName] || '').trim();
      if (val) env[keyName] = val;
    } catch {
      // Ignore unreadable key source; doctor / runner will surface missing_env_key
    }
  }
  return env;
}

function runPythonJson(pythonBin, args, { env, timeoutMs = 20000 } = {}) {
  return new Promise((resolvePromise) => {
    execFile(
      pythonBin,
      ['-B', ...args],
      { env, timeout: timeoutMs, maxBuffer: 8 * 1024 * 1024, windowsHide: true },
      (error, stdout, stderr) => {
        const rc = error && typeof error.code === 'number' ? error.code : (error ? 1 : 0);
        const outStr = String(stdout || '').trim();
        const errStr = maskSecrets(String(stderr || '').trim());
        let data = null;
        if (outStr) {
          try {
            data = JSON.parse(outStr);
          } catch {
            // Try extracting trailing JSON block if preceded by log line
            const idx = outStr.indexOf('{');
            if (idx >= 0) {
              try { data = JSON.parse(outStr.slice(idx)); } catch {}
            }
          }
        }
        resolvePromise({ rc, data, stdout: maskSecrets(outStr), stderr: errStr });
      }
    );
  });
}

function isPidAlive(pid) {
  const n = Number(pid);
  if (!Number.isInteger(n) || n <= 0) return false;
  try {
    process.kill(n, 0);
    return true;
  } catch (err) {
    return err?.code === 'EPERM';
  }
}

export function readWatchLockInfo(codexHome) {
  if (!codexHome) return { running: false, pid: 0, startedStr: '' };
  const lockPath = join(codexHome, 'relay_guard', 'runner_watch.lock');
  if (!existsSync(lockPath)) return { running: false, pid: 0, startedStr: '' };
  try {
    const data = JSON.parse(readFileSync(lockPath, 'utf8'));
    const pid = Number(data?.pid || 0);
    return {
      running: isPidAlive(pid),
      pid,
      startedStr: String(data?.started_str || ''),
    };
  } catch {
    return { running: false, pid: 0, startedStr: '' };
  }
}

function readGitDiffNumstat(cwd) {
  if (!cwd || !existsSync(join(cwd, '.git'))) return [];
  try {
    const out = execFileSync('git', ['-C', cwd, 'diff', '--numstat'], {
      encoding: 'utf8',
      timeout: 2500,
      windowsHide: true,
    });
    const list = [];
    for (const line of out.split(/\r?\n/)) {
      const parts = line.split('\t');
      if (parts.length === 3) {
        list.push({
          path: parts[2],
          added: /^\d+$/.test(parts[0]) ? Number(parts[0]) : 0,
          removed: /^\d+$/.test(parts[1]) ? Number(parts[1]) : 0,
        });
      }
    }
    return list;
  } catch {
    return [];
  }
}

function readGitDiffNumstatCached(cwd) {
  if (!cwd || !existsSync(join(cwd, '.git'))) return [];
  const key = cwd.toLowerCase();
  const now = Date.now();
  const cached = gitDiffCache.get(key);
  if (cached && (now - cached.at < 6000 || cached.pending)) {
    return cached.list;
  }
  const entry = { at: cached?.at || 0, pending: true, list: cached?.list || [] };
  gitDiffCache.set(key, entry);
  execFile('git', ['-C', cwd, 'diff', '--numstat'], { encoding: 'utf8', timeout: 2500, windowsHide: true }, (err, stdout) => {
    const list = [];
    if (!err && stdout) {
      for (const line of String(stdout).split(/\r?\n/)) {
        const parts = line.split('\t');
        if (parts.length === 3) {
          list.push({
            path: parts[2],
            added: /^\d+$/.test(parts[0]) ? Number(parts[0]) : 0,
            removed: /^\d+$/.test(parts[1]) ? Number(parts[1]) : 0,
          });
        }
      }
    }
    gitDiffCache.set(key, { at: Date.now(), pending: false, list: err ? entry.list : list });
  });
  return entry.list;
}

function readJsonSafe(filePath) {
  if (!filePath || !existsSync(filePath)) return null;
  try {
    return JSON.parse(readFileSync(filePath, 'utf8'));
  } catch {
    return null;
  }
}

function readLocalAccountQuick(codexHome) {
  const reg = readJsonSafe(join(codexHome, 'relay_guard', 'account_registry.json'));
  if (!reg || typeof reg !== 'object') return null;
  const map = reg.accounts && typeof reg.accounts === 'object' ? reg.accounts : {};
  const activeId = String(reg.active_account_id || reg.primary_account_id || '').trim();
  if (activeId && map[activeId]) {
    return { account_id: activeId, label: String(map[activeId]?.label || '') };
  }
  const entries = Object.entries(map);
  const norm = String(codexHome || '').toLowerCase();
  const hit = entries.find(([, a]) => String(a?.codex_home || a?.home || '').toLowerCase() === norm) || entries[0];
  if (hit) {
    const [key, val] = hit;
    const id = String(val?.account_id || key || '').trim();
    if (id) return { account_id: id, label: String(val?.label || '') };
  }
  return null;
}

function readLocalControl(codexHome) {
  const d = readJsonSafe(join(codexHome, 'relay_guard', 'runner_control.json'));
  return {
    paused: Boolean(d?.paused),
    pauseReason: String(d?.reason || ''),
  };
}

function readLocalBreaker(codexHome, maxConc) {
  const baseMax = Math.max(1, Number(maxConc) || 1);
  const d = readJsonSafe(join(codexHome, 'relay_guard', 'circuit_breaker.json'));
  if (!d || typeof d !== 'object') {
    return {
      state: 'OPEN',
      consecutive_429: 0,
      cooldown_until: 0,
      throttled_by_429: false,
      recommended_max_concurrency: baseMax,
      last_reason: '',
    };
  }
  const nowSec = Date.now() / 1000;
  let state = String(d.state || 'OPEN');
  if (state === 'COOLDOWN_429' && Number(d.cooldown_until || 0) > 0 && nowSec >= Number(d.cooldown_until)) {
    state = 'OPEN';
  }
  const lastReason = String(d.last_reason || '');
  const throttled = 'throttled_by_429' in d
    ? Boolean(d.throttled_by_429)
    : Boolean(state === 'COOLDOWN_429' || Number(d.consecutive_429 || 0) > 0 || (lastReason.includes('429') && lastReason !== 'manual_reset'));

  let recommended = Number(d.recommended_max_concurrency || 0);
  if (state === 'HALT_403') {
    recommended = 0;
  } else if (!throttled) {
    recommended = baseMax;
  } else if (recommended <= 0) {
    recommended = Math.max(1, Math.floor(baseMax / 2));
  }
  return { ...d, state, throttled_by_429: throttled, recommended_max_concurrency: recommended };
}

function readQuickManifestSummary(tasksPath, rawWorkers) {
  if (!tasksPath || !existsSync(tasksPath)) {
    return { valid_tasks: 0, pending_count: 0, pending_preview: [], issue_count: 0 };
  }
  let tasks = [];
  try {
    const st = statSync(tasksPath);
    const prev = manifestFileCache.get(tasksPath);
    if (prev && prev.size === st.size && prev.mtimeMs === st.mtimeMs) {
      tasks = prev.tasks;
    } else {
      const parsed = JSON.parse(readFileSync(tasksPath, 'utf8'));
      tasks = Array.isArray(parsed?.tasks) ? parsed.tasks : [];
      manifestFileCache.set(tasksPath, { size: st.size, mtimeMs: st.mtimeMs, tasks });
    }
  } catch {
    return { valid_tasks: 0, pending_count: 0, pending_preview: [], issue_count: 0 };
  }
  const claimed = new Set();
  for (const w of rawWorkers) {
    if (w.kind !== 'new' || !w.id) continue;
    if (
      w.status === 'starting' ||
      w.status === 'running' ||
      w.status === 'done' ||
      Number(w.attempts || 0) >= 2 ||
      String(w.thread_id || '').trim()
    ) {
      claimed.add(String(w.id));
    }
  }
  const pending = tasks.filter(t => t && t.id && !claimed.has(String(t.id)));
  return {
    valid_tasks: tasks.length,
    pending_count: pending.length,
    pending_preview: pending.slice(0, 10).map(t => String(t.id)),
    issue_count: 0,
  };
}

function readAllRunnerWorkers(codexHome) {
  const wdir = join(codexHome, 'relay_guard', 'runner_workers');
  if (!existsSync(wdir)) return [];
  const items = [];
  let names;
  try {
    names = readdirSync(wdir).filter(n => n.endsWith('.json'));
  } catch {
    return [];
  }
  for (const name of names) {
    const full = join(wdir, name);
    try {
      const st = statSync(full);
      const cached = workerFileCache.get(full);
      if (cached && cached.size === st.size && cached.mtimeMs === st.mtimeMs) {
        items.push(cached.data);
        continue;
      }
      const raw = JSON.parse(readFileSync(full, 'utf8'));
      workerFileCache.set(full, { size: st.size, mtimeMs: st.mtimeMs, data: raw });
      items.push(raw);
    } catch {}
  }
  items.sort((a, b) => Number(b.started_at || 0) - Number(a.started_at || 0));
  return items;
}

export function createRunnerBridge(env = process.env, { onSlowUpdate } = {}) {
  const scripts = locateRepoScripts(env);
  const pythonBin = locatePythonBin(env);
  const codexBin = locateCodexBin(env);

  function invalidateCache(profileId) {
    if (profileId) slowStatusCache.delete(profileId);
    else slowStatusCache.clear();
  }

  function refreshSlowStatusBg(profile, { homeExists, tasksExists }) {
    if (!homeExists) return Promise.resolve(null);
    const prev = slowStatusCache.get(profile.id);
    if (prev?.promise) return prev.promise;
    const childEnv = buildChildEnv(profile, env);
    const statusArgs = [
      scripts.runnerPath,
      '--codex-home', profile.codexHome,
      '--max-concurrency', String(profile.maxConcurrency),
      'status',
      '--hours', String(profile.hours),
      '--json',
    ];
    if (tasksExists) {
      statusArgs.splice(statusArgs.length - 1, 0, '--tasks', profile.tasksPath);
    }
    const promise = runPythonJson(pythonBin, statusArgs, { env: childEnv, timeoutMs: 15000 }).then((res) => {
      const entry = {
        at: Date.now(),
        promise: null,
        data: res.data || prev?.data || null,
        error: res.rc !== 0 && !res.data ? (res.stderr || `status exit ${res.rc}`) : '',
      };
      slowStatusCache.set(profile.id, entry);
      if (typeof onSlowUpdate === 'function') {
        try { onSlowUpdate(profile.id); } catch {}
      }
      return entry;
    }).catch((err) => {
      const entry = { at: Date.now(), promise: null, data: prev?.data || null, error: err?.message || 'status_error' };
      slowStatusCache.set(profile.id, entry);
      return entry;
    });
    slowStatusCache.set(profile.id, { at: prev?.at || 0, promise, data: prev?.data || null, error: prev?.error || '' });
    return promise;
  }

  async function collectState(profile, { force = false, waitSlow = false } = {}) {
    if (!profile) throw new Error('未选择调度目录');
    const t0 = Date.now();
    const homeExists = Boolean(profile.codexHome && existsSync(profile.codexHome));
    const tasksExists = Boolean(profile.tasksPath && existsSync(profile.tasksPath));

    let slowEntry = slowStatusCache.get(profile.id);
    const slowStale = !slowEntry || (Date.now() - slowEntry.at > 15000);
    if (homeExists && (force || slowStale)) {
      const p = refreshSlowStatusBg(profile, { homeExists, tasksExists });
      // Never block initial page load or SSE push; only await when explicitly requested
      if (waitSlow && !slowEntry?.data) {
        slowEntry = await p;
      }
    }

    const watchLock = readWatchLockInfo(profile.codexHome);
    const localCtrl = homeExists ? readLocalControl(profile.codexHome) : { paused: false, pauseReason: '' };
    const localBreaker = homeExists
      ? readLocalBreaker(profile.codexHome, profile.maxConcurrency)
      : { state: 'OPEN', consecutive_429: 0, recommended_max_concurrency: profile.maxConcurrency };

    const rawWorkers = homeExists ? readAllRunnerWorkers(profile.codexHome) : [];
    const activeThreadIds = new Set();
    const activeCwds = new Set();
    for (const w of rawWorkers) {
      if (w.status === 'running' || w.status === 'starting') {
        if (w.thread_id) activeThreadIds.add(String(w.thread_id).toLowerCase());
        if (w.cwd) activeCwds.add(String(w.cwd).toLowerCase());
      }
    }
    const rolloutMap = homeExists
      ? scanCodexHomeRollouts(profile.codexHome, { activeThreadIds, activeCwds, limit: 80 })
      : new Map();
    const rolloutByCwd = new Map();
    for (const r of rolloutMap.values()) {
      if (!r.cwd) continue;
      const ck = r.cwd.toLowerCase();
      const prev = rolloutByCwd.get(ck);
      if (!prev || r.mtimeMs > prev.mtimeMs) rolloutByCwd.set(ck, r);
    }

    const newWorkerByTid = new Map();
    for (const w of rawWorkers) {
      if (w.kind === 'new' && w.thread_id) {
        newWorkerByTid.set(String(w.thread_id).toLowerCase(), w);
      }
    }

    const enrichWorker = (w) => {
      const tid = String(w.thread_id || '').toLowerCase();
      const orig = w.kind === 'resume' && tid ? newWorkerByTid.get(tid) : null;
      const r = (tid && rolloutMap.get(tid)) || (w.cwd && rolloutByCwd.get(String(w.cwd).toLowerCase())) || null;
      const cwd = String(w.cwd || orig?.cwd || r?.cwd || '');
      const isActive = w.status === 'running' || w.status === 'starting';
      const userTurns = r ? r.userTurns : Number(w.completed_turns || 0);
      const assistantRounds = r ? r.assistantRounds : Number(w.last_assistant_rounds || 0);
      const apiRounds = r ? r.apiRounds : assistantRounds;
      const touched = isActive && cwd ? readGitDiffNumstatCached(cwd) : [];
      const startedAt = Number(w.started_at || 0);
      const finishedAt = Number(w.finished_at || 0);
      const durationSec = startedAt > 0
        ? Math.max(0, Math.round((isActive ? Date.now() / 1000 : (finishedAt || Date.now() / 1000)) - startedAt))
        : 0;
      const rawId = String(w.id || '');
      const displayId = w.kind === 'resume'
        ? `🔁 回补 · ${orig?.id || (cwd ? basename(cwd) : rawId)}`
        : rawId;
      return {
        id: displayId,
        rawId,
        kind: String(w.kind || 'new'),
        status: String(w.status || 'unknown'),
        cwd,
        threadId: tid || (r?.threadId || ''),
        codexPid: Number(w.codex_pid || w.worker_pid || 0),
        workerPid: Number(w.worker_pid || 0),
        model: String(w.model || r?.model || ''),
        reasoningEffort: String(w.reasoning_effort || ''),
        userTurns,
        assistantRounds,
        apiRounds,
        remainingTo80: Math.max(0, 80 - assistantRounds),
        remainingTo68: Math.max(0, 68 - assistantRounds),
        missingToolCount: r ? r.missingToolCount : 0,
        lastInputTokens: r ? r.lastInputTokens : 0,
        contextMax: r ? r.contextMax : 258400,
        summary: r?.lastSummary || '',
        errorKind: String(w.error_kind || ''),
        earlyStopReason: String(w.early_stop_reason || ''),
        startedStr: String(w.started_str || ''),
        finishedStr: String(w.finished_str || ''),
        durationSec,
        touchedFilesCount: touched.length,
        touchedFiles: touched.slice(0, 8),
      };
    };

    const enriched = rawWorkers.map(enrichWorker);
    const activeWorkers = enriched.filter(w => w.status === 'running' || w.status === 'starting');
    const doneWorkers = enriched.filter(w => w.status === 'done');
    const failedWorkers = enriched.filter(w => w.status === 'failed' || w.status === 'stale_exited');

    const st = slowEntry?.data || {};
    const quickManifest = readQuickManifestSummary(profile.tasksPath, rawWorkers);
    const quickAcct = homeExists ? readLocalAccountQuick(profile.codexHome) : null;
    const effectiveCap = localBreaker.state === 'HALT_403'
      ? 0
      : Math.min(profile.maxConcurrency, Number(localBreaker.recommended_max_concurrency || profile.maxConcurrency));

    const resumeOverview = st.resume_overview || { candidates_total: 0, eligible_now: 0, blocked_by_reason: {} };
    const manifestObj = tasksExists ? quickManifest : (st.manifest || quickManifest);
    const accountObj = st.account || quickAcct || { account_id: homeExists ? '-' : '未初始化' };
    const doneSlice = doneWorkers.slice(0, 60);
    const failedSlice = failedWorkers.slice(0, 40);

    // Deterministic content signature (omits fetchedAt/latencyMs) for zero-jitter SSE diffing
    const sig = JSON.stringify([
      profile.id,
      accountObj.account_id,
      localCtrl.paused,
      localBreaker.state,
      localBreaker.consecutive_429 || 0,
      effectiveCap,
      watchLock.running,
      watchLock.pid,
      resumeOverview.eligible_now || 0,
      resumeOverview.candidates_total || 0,
      manifestObj.pending_count || 0,
      doneWorkers.length,
      failedWorkers.length,
      activeWorkers.map(w => [w.id, w.userTurns, w.assistantRounds, w.lastInputTokens, w.touchedFilesCount, w.summary, w.codexPid]),
      doneSlice.slice(0, 5).map(w => [w.id, w.userTurns, w.assistantRounds, w.finishedStr]),
    ]);

    return {
      sig,
      fetchedAt: Date.now(),
      fetchedStr: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
      latencyMs: Date.now() - t0,
      profile,
      homeExists,
      tasksExists,
      codexBinAvailable: Boolean(codexBin),
      watchLock,
      account: accountObj,
      paused: localCtrl.paused,
      pauseReason: localCtrl.pauseReason,
      breaker: localBreaker,
      effectiveMaxConcurrency: effectiveCap,
      liveCodexProcs: activeWorkers.length,
      occupiedSlots: activeWorkers.length,
      resumeOverview,
      manifest: manifestObj,
      counts: {
        active: activeWorkers.length,
        done: doneWorkers.length,
        failed: failedWorkers.length,
        totalWorkers: enriched.length,
      },
      activeWorkers,
      doneWorkers: doneSlice,
      failedWorkers: failedSlice,
      statusError: slowEntry?.error || '',
    };
  }

  async function startWatch(profile, { preservePause = false } = {}) {
    if (!profile?.codexHome || !existsSync(profile.codexHome)) {
      throw new Error('目标 CODEX_HOME 目录不存在，请先创建或初始化配置');
    }
    if (!profile.tasksPath || !existsSync(profile.tasksPath)) {
      throw new Error('请先配置或导入有效的 tasks.json 任务清单');
    }
    const lock = readWatchLockInfo(profile.codexHome);
    if (lock.running) {
      throw new Error(`该目录已有运行中的 watch 巡检进程 (PID ${lock.pid})，无需重复启动`);
    }
    const childEnv = buildChildEnv(profile, env);
    // Automatically unpause if user explicitly clicked Start (preserve pause state during param hot-reload)
    if (!preservePause) {
      await runPythonJson(pythonBin, [
        scripts.runnerPath, '--codex-home', profile.codexHome, '--max-concurrency', String(profile.maxConcurrency),
        'resume-dispatch', '--json',
      ], { env: childEnv, timeoutMs: 10000 });
    }

    const args = [
      '-u', '-B', scripts.runnerPath,
      '--codex-home', profile.codexHome,
      '--max-concurrency', String(profile.maxConcurrency),
      'watch',
      '--tasks', profile.tasksPath,
      '--hours', String(profile.hours),
      '--max-target-rounds', String(profile.maxTargetRounds),
      '--interval', String(profile.intervalSec),
    ];
    if (profile.maxNewTasks > 0) args.push('--max-new-tasks', String(profile.maxNewTasks));
    if (profile.stopWhenIdle) args.push('--stop-when-idle');
    if (profile.envFile) args.push('--env-file', profile.envFile);
    if (profile.model) args.push('--model', profile.model);
    if (profile.reasoningEffort) args.push('--reasoning-effort', profile.reasoningEffort);
    if (codexBin) args.push('--codex-bin', codexBin);

    const logDir = join(profile.codexHome, 'relay_guard');
    mkdirSync(logDir, { recursive: true });
    const child = spawn(pythonBin, args, {
      env: childEnv,
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
    });
    child.unref();
    invalidateCache(profile.id);
    return { ok: true, pid: child.pid || 0, message: `已启动后台 watch（并发 ${profile.maxConcurrency}，早停 ${profile.maxTargetRounds} 轮，间隔 ${profile.intervalSec}s）` };
  }

  async function pauseWatch(profile) {
    const childEnv = buildChildEnv(profile, env);
    const res = await runPythonJson(pythonBin, [
      scripts.runnerPath, '--codex-home', profile.codexHome, '--max-concurrency', String(profile.maxConcurrency),
      'pause', '--reason', 'dashboard_manual_pause', '--json',
    ], { env: childEnv });
    invalidateCache(profile.id);
    return { ok: res.rc === 0, result: res.data, stderr: res.stderr };
  }

  async function resumeDispatch(profile) {
    const childEnv = buildChildEnv(profile, env);
    const res = await runPythonJson(pythonBin, [
      scripts.runnerPath, '--codex-home', profile.codexHome, '--max-concurrency', String(profile.maxConcurrency),
      'resume-dispatch', '--json',
    ], { env: childEnv });
    invalidateCache(profile.id);
    return { ok: res.rc === 0, result: res.data, stderr: res.stderr };
  }

  async function stopWatchGraceful(profile) {
    const pauseRes = await pauseWatch(profile);
    const state = await collectState(profile, { force: true });
    const lock = readWatchLockInfo(profile.codexHome);
    if (state.counts.active > 0) {
      return {
        ok: true,
        watchStopped: false,
        message: `已安全暂停新派发（当前仍有 ${state.counts.active} 路任务在跑，绝不强杀进程；等自然收尾后 watch 会自动退出）。`,
        pauseRes,
      };
    }
    if (lock.running && lock.pid > 0) {
      try {
        process.kill(lock.pid, 'SIGTERM');
      } catch {}
    }
    invalidateCache(profile.id);
    return { ok: true, watchStopped: true, message: '已停止空闲中的 watch 巡检进程。' };
  }

  async function hotReloadWatchIfRunning(prevProfile, nextProfile) {
    if (!nextProfile?.codexHome || !existsSync(nextProfile.codexHome)) {
      return { reloaded: false };
    }
    const lock = readWatchLockInfo(nextProfile.codexHome);
    if (!lock.running || lock.pid <= 0) {
      return { reloaded: false };
    }
    const watchKeys = [
      'maxConcurrency',
      'maxTargetRounds',
      'intervalSec',
      'maxNewTasks',
      'stopWhenIdle',
      'tasksPath',
      'model',
      'reasoningEffort',
      'hours',
    ];
    const changed = !prevProfile || watchKeys.some(k => prevProfile[k] !== nextProfile[k]);
    if (!changed) {
      return { reloaded: false };
    }
    const wasPaused = readLocalControl(nextProfile.codexHome).paused;
    try {
      process.kill(lock.pid, 'SIGTERM');
    } catch {}
    const deadline = Date.now() + 2500;
    while (Date.now() < deadline && isPidAlive(lock.pid)) {
      await new Promise(r => setTimeout(r, 80));
    }
    if (isPidAlive(lock.pid)) {
      return { reloaded: false, error: `旧巡检进程 PID ${lock.pid} 未能在 2.5s 内退出，未重复拉起` };
    }
    try {
      unlinkSync(join(nextProfile.codexHome, 'relay_guard', 'runner_watch.lock'));
    } catch {}
    const started = await startWatch(nextProfile, { preservePause: wasPaused });
    return {
      reloaded: true,
      oldPid: lock.pid,
      pid: started.pid,
      message: `已热重载巡检进程（并发 ${nextProfile.maxConcurrency}，早停 ${nextProfile.maxTargetRounds} 轮，不断开运行中任务）`,
    };
  }

  async function resetBreaker(profile) {
    const childEnv = buildChildEnv(profile, env);
    const res = await runPythonJson(pythonBin, [
      scripts.guardPath, '--codex-home', profile.codexHome, '--max-concurrency', String(profile.maxConcurrency),
      'breaker', '--reset', '--json',
    ], { env: childEnv });
    invalidateCache(profile.id);
    return { ok: res.rc === 0, result: res.data, stderr: res.stderr };
  }

  async function runDoctor(profile) {
    const childEnv = buildChildEnv(profile, env);
    const res = await runPythonJson(pythonBin, [
      scripts.guardPath, '--codex-home', profile.codexHome, 'doctor', '--json',
    ], { env: childEnv });
    return { ok: res.rc === 0, result: res.data, stderr: res.stderr };
  }

  async function validateTasks(profile, { rawJson = '', saveToPath = '' } = {}) {
    const childEnv = buildChildEnv(profile, env);
    let targetPath = saveToPath || profile.tasksPath;
    let tempFile = '';
    try {
      if (rawJson && rawJson.trim()) {
        // Parse JSON first so malformed text fails fast before touching disk
        const parsed = JSON.parse(rawJson);
        if (!parsed || !Array.isArray(parsed.tasks)) {
          throw new Error('JSON 必须包含顶层 "tasks" 数组');
        }
        tempFile = join(tmpdir(), `relay_validate_${process.pid}_${Date.now()}.json`);
        writeFileSync(tempFile, `${JSON.stringify(parsed, null, 2)}\n`, 'utf8');
        const res = await runPythonJson(pythonBin, [
          scripts.runnerPath, 'validate', '--tasks', tempFile, '--json',
        ], { env: childEnv, timeoutMs: 25000 });
        const valid = Boolean(res.data?.ok);
        let savedPath = '';
        if (valid && saveToPath) {
          mkdirSync(dirname(saveToPath), { recursive: true });
          writeFileSync(saveToPath, `${JSON.stringify(parsed, null, 2)}\n`, 'utf8');
          savedPath = saveToPath;
          invalidateCache(profile.id);
        }
        return { ok: valid, savedPath, result: res.data, stderr: res.stderr };
      }
      if (!targetPath || !existsSync(targetPath)) {
        throw new Error('任务清单文件不存在');
      }
      const res = await runPythonJson(pythonBin, [
        scripts.runnerPath, 'validate', '--tasks', targetPath, '--json',
      ], { env: childEnv, timeoutMs: 25000 });
      return { ok: Boolean(res.data?.ok), savedPath: '', result: res.data, stderr: res.stderr };
    } finally {
      if (tempFile) {
        try { unlinkSync(tempFile); } catch {}
      }
    }
  }

  function initIsolatedProfile({ codexHome, baseUrl = 'https://api.pirten.com', envKeyName = 'PIRTEN_API_KEY', model = 'gpt-6.3-astra', reasoningEffort = 'ultra' }) {
    const target = resolve(String(codexHome || '').trim());
    mkdirSync(target, { recursive: true });
    const cfgPath = join(target, 'config.toml');
    const createdConfig = !existsSync(cfgPath);
    if (createdConfig) {
      const catalogPath = join(homedir(), '.codex', 'cc-switch-model-catalog.json');
      const catalogLine = existsSync(catalogPath) ? `model_catalog_json = '${catalogPath}'\n` : '';
      const cfg = [
        'cli_auth_credentials_store = "file"',
        'sandbox_mode = "danger-full-access"',
        'approvals_reviewer = "user"',
        `model = "${model}"`,
        `model_reasoning_effort = "${reasoningEffort}"`,
        'model_reasoning_summary = "auto"',
        'service_tier = "default"',
        'model_provider = "custom"',
        catalogLine.trimEnd(),
        '',
        '[model_providers.custom]',
        'name = "custom"',
        'wire_api = "responses"',
        'supports_websockets = true',
        'requires_openai_auth = false',
        `base_url = "${baseUrl}"`,
        `env_key = "${envKeyName || 'PIRTEN_API_KEY'}"`,
        'request_max_retries = 6',
        'stream_max_retries = 4',
        'stream_idle_timeout_ms = 120000',
        '',
        '[features]',
        'respect_system_proxy = true',
        'responses_websockets_v2 = true',
        '',
        '[agents]',
        'max_threads = 1',
        'max_depth = 1',
        '',
      ].filter((line, idx, arr) => !(line === '' && arr[idx - 1] === '')).join('\n');
      writeFileSync(cfgPath, cfg, 'utf8');
    }
    const dstAgents = join(target, 'AGENTS.md');
    let copiedAgents = false;
    if (!existsSync(dstAgents) && existsSync(scripts.agentsTemplate)) {
      copyFileSync(scripts.agentsTemplate, dstAgents);
      copiedAgents = true;
    }
    return { ok: true, codexHome: target, createdConfig, copiedAgents };
  }

  async function exportAcceptanceReport(profile) {
    const state = await collectState(profile, { force: true });
    const now = new Date();
    const pad = n => String(n).padStart(2, '0');
    const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
    const reportDir = dirname(profile.codexHome);
    const filename = `acceptance_report_${profile.id}_${stamp}.md`;
    const reportPath = join(reportDir, filename);

    const doneList = readAllRunnerWorkers(profile.codexHome).filter(w => w.status === 'done');
    const rolloutMap = scanCodexHomeRollouts(profile.codexHome, { limit: 300 });
    const lines = [
      `# Codex 调度验收报告 — ${profile.label}`,
      '',
      `- **生成时间**：${now.toLocaleString('zh-CN', { hour12: false })}`,
      `- **调度目录**：\`${profile.codexHome}\``,
      `- **账号指纹**：\`${state.account?.account_id || '-'}\``,
      `- **熔断状态**：\`${state.breaker?.state || 'OPEN'}\`（连续 429：${state.breaker?.consecutive_429 || 0}）`,
      `- **总览统计**：已完成 **${state.counts.done}** 条 | 进行中 **${state.counts.active}** 条 | 失败/异常 **${state.counts.failed}** 条 | 待派 **${state.manifest?.pending_count || 0}** 条 | 待回补 **${state.resumeOverview?.eligible_now || 0}** 条`,
      '',
      '## 一、已完成任务明细',
      '',
      '| 任务 ID | 用户回合 | 助手轮数 | 结束方式 | 改动文件数 | 完成时间 | 目录 |',
      '| :--- | :---: | :---: | :--- | :---: | :--- | :--- |',
    ];

    for (const w of doneList) {
      const tid = String(w.thread_id || '').toLowerCase();
      const r = tid ? rolloutMap.get(tid) : null;
      const u = r ? r.userTurns : Number(w.completed_turns || 0);
      const a = r ? r.assistantRounds : Number(w.last_assistant_rounds || 0);
      const diff = w.cwd ? readGitDiffNumstat(w.cwd) : [];
      const addSum = diff.reduce((s, x) => s + x.added, 0);
      const remSum = diff.reduce((s, x) => s + x.removed, 0);
      const diffLabel = diff.length > 0 ? `${diff.length} (+${addSum}/-${remSum})` : '0';
      lines.push(`| \`${w.id}\` | ${u} | ${a} | ${w.early_stop_reason || 'completed'} | ${diffLabel} | ${w.finished_str || '-'} | ${w.cwd ? basename(w.cwd) : '-'} |`);
    }
    if (doneList.length === 0) {
      lines.push('| （暂无已完成任务） | - | - | - | - | - | - |');
    }

    if (state.failedWorkers.length > 0) {
      lines.push('', '## 二、异常 / 失败记录', '', '| 任务 ID | 状态 | 错误类型 | 尝试轮数 | 时间 |', '| :--- | :--- | :--- | :---: | :--- |');
      for (const fw of state.failedWorkers) {
        lines.push(`| \`${fw.id}\` | ${fw.status} | ${fw.errorKind || '-'} | ${fw.userTurns}/${fw.assistantRounds} | ${fw.finishedStr || fw.startedStr || '-'} |`);
      }
    }

    const markdown = `${lines.join('\n')}\n`;
    mkdirSync(reportDir, { recursive: true });
    writeFileSync(reportPath, markdown, 'utf8');
    return {
      ok: true,
      path: reportPath,
      filename,
      markdown,
      stats: {
        done: state.counts.done,
        active: state.counts.active,
        failed: state.counts.failed,
        pending: state.manifest?.pending_count || 0,
      },
    };
  }

  return {
    scripts,
    pythonBin,
    codexBin,
    collectState,
    invalidateCache,
    invalidateDirIndex,
    startWatch,
    hotReloadWatchIfRunning,
    pauseWatch,
    resumeDispatch,
    stopWatchGraceful,
    resetBreaker,
    runDoctor,
    validateTasks,
    initIsolatedProfile,
    exportAcceptanceReport,
  };
}
