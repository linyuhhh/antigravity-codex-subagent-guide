import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';

export function getDefaultStorePath(env = process.env) {
  if (env.RELAY_DASHBOARD_CONFIG) return resolve(env.RELAY_DASHBOARD_CONFIG);
  const appData = env.ANTIGRAVITY_APP_DATA_DIR || join(homedir(), '.gemini', 'antigravity');
  return join(appData, 'plugin_data', 'agy-codex-relay-dashboard', 'profiles.json');
}

export function normalizeProfileInput(raw = {}, fallbackId = '') {
  const id = String(raw.id || fallbackId || '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/^-+|-+$/g, '') || `profile-${Date.now()}`;
  const codexHome = String(raw.codexHome || '').trim();
  const tasksPath = String(raw.tasksPath || '').trim();
  const label = String(raw.label || id).trim() || id;
  const envKeyName = String(raw.envKeyName || '').trim().replace(/[^A-Za-z0-9_]/g, '');
  const keySourceFile = String(raw.keySourceFile || '').trim();
  const envFile = String(raw.envFile || '').trim();
  const maxConcurrency = Math.min(64, Math.max(1, Number.parseInt(raw.maxConcurrency, 10) || 2));
  const maxTargetRounds = Math.min(75, Math.max(15, Number.parseInt(raw.maxTargetRounds, 10) || 20));
  const intervalSec = Math.min(600, Math.max(5, Number.parseInt(raw.intervalSec, 10) || 30));
  const maxNewTasks = Math.max(0, Number.parseInt(raw.maxNewTasks, 10) || 0);
  const hours = Math.min(168, Math.max(1, Number.parseInt(raw.hours, 10) || 36));
  const stopWhenIdle = raw.stopWhenIdle === undefined ? true : Boolean(raw.stopWhenIdle);
  const model = String(raw.model || '').trim();
  const reasoningEffort = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'].includes(String(raw.reasoningEffort || '').trim())
    ? String(raw.reasoningEffort).trim()
    : '';
  return {
    id,
    label,
    codexHome,
    tasksPath,
    envKeyName,
    keySourceFile,
    envFile,
    maxConcurrency,
    maxTargetRounds,
    intervalSec,
    maxNewTasks,
    hours,
    stopWhenIdle,
    model,
    reasoningEffort,
  };
}

export function discoverDefaultProfiles(env = process.env) {
  const home = homedir();
  const scratchRoot = join(env.ANTIGRAVITY_APP_DATA_DIR || join(home, '.gemini', 'antigravity'), 'scratch');
  const bridgeCfg = join(home, 'AppData', 'Local', 'CodexRelayVoiceBridge', 'bridge-config.json');
  const found = [];

  const candidates = [
    {
      id: 'github200-google',
      label: '谷歌账号调度 (github200-google)',
      codexHome: join(scratchRoot, 'github200-google', '.codex_home'),
      tasksPath: join(scratchRoot, 'github200-google', 'tasks_queue_google.json'),
      envKeyName: 'PIRTEN_API_KEY',
      keySourceFile: existsSync(bridgeCfg) ? bridgeCfg : '',
      maxConcurrency: 2,
      maxTargetRounds: 20,
      intervalSec: 30,
      stopWhenIdle: true,
    },
    {
      id: 'github200-4c',
      label: '历史队列目录 (github200-4c)',
      codexHome: join(scratchRoot, 'github200-4c', '.codex_home'),
      tasksPath: join(scratchRoot, 'github200-4c', 'tasks_queue_4c.json'),
      maxConcurrency: 1,
      maxTargetRounds: 20,
      intervalSec: 30,
      stopWhenIdle: true,
    },
    {
      id: 'default-codex',
      label: '默认 Codex 目录 (~/.codex)',
      codexHome: join(home, '.codex'),
      tasksPath: '',
      maxConcurrency: 1,
      maxTargetRounds: 20,
      intervalSec: 60,
      stopWhenIdle: true,
    },
  ];

  for (const item of candidates) {
    if (existsSync(item.codexHome) || item.id === 'default-codex') {
      found.push(normalizeProfileInput(item, item.id));
    }
  }
  return found;
}

function atomicWriteJson(filePath, data) {
  mkdirSync(dirname(filePath), { recursive: true });
  const tmp = `${filePath}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(data, null, 2)}\n`, 'utf8');
  renameSync(tmp, filePath);
}

export function createProfileStore(storePath = getDefaultStorePath(), env = process.env) {
  function loadState() {
    if (existsSync(storePath)) {
      try {
        const parsed = JSON.parse(readFileSync(storePath, 'utf8'));
        const list = Array.isArray(parsed?.profiles)
          ? parsed.profiles.map(p => normalizeProfileInput(p, p?.id))
          : [];
        if (list.length > 0) {
          const activeId = list.some(p => p.id === parsed.activeProfileId)
            ? parsed.activeProfileId
            : list[0].id;
          return { version: 1, activeProfileId: activeId, profiles: list };
        }
      } catch {
        // Fall through to discovery on malformed file
      }
    }
    const discovered = discoverDefaultProfiles(env);
    const initial = {
      version: 1,
      activeProfileId: discovered[0]?.id || 'default-codex',
      profiles: discovered,
    };
    try {
      atomicWriteJson(storePath, initial);
    } catch {
      // Read-only fallback
    }
    return initial;
  }

  function saveState(state) {
    atomicWriteJson(storePath, {
      version: 1,
      activeProfileId: state.activeProfileId,
      profiles: state.profiles.map(p => normalizeProfileInput(p, p.id)),
    });
    return loadState();
  }

  return {
    storePath,
    list() {
      return loadState();
    },
    get(profileId) {
      const st = loadState();
      const targetId = profileId || st.activeProfileId;
      return st.profiles.find(p => p.id === targetId) || st.profiles[0] || null;
    },
    setActive(profileId) {
      const st = loadState();
      if (!st.profiles.some(p => p.id === profileId)) {
        throw new Error(`未找到调度目录配置: ${profileId}`);
      }
      st.activeProfileId = profileId;
      return saveState(st);
    },
    upsert(input, { setActive = false } = {}) {
      const st = loadState();
      const normalized = normalizeProfileInput(input, input?.id);
      if (!normalized.codexHome) {
        throw new Error('CODEX_HOME 目录路径不能为空');
      }
      const idx = st.profiles.findIndex(p => p.id === normalized.id);
      if (idx >= 0) {
        st.profiles[idx] = { ...st.profiles[idx], ...normalized };
      } else {
        st.profiles.push(normalized);
      }
      if (setActive || st.profiles.length === 1) {
        st.activeProfileId = normalized.id;
      }
      return saveState(st);
    },
    remove(profileId) {
      const st = loadState();
      if (st.profiles.length <= 1) {
        throw new Error('至少保留一个调度目录配置');
      }
      const next = st.profiles.filter(p => p.id !== profileId);
      if (next.length === st.profiles.length) {
        throw new Error(`未找到调度目录配置: ${profileId}`);
      }
      st.profiles = next;
      if (st.activeProfileId === profileId) {
        st.activeProfileId = next[0].id;
      }
      return saveState(st);
    },
  };
}
