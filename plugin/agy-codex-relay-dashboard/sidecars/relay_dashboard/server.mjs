/**
 * Dual-mode HTTP + SSE real-time server:
 * 1) Antigravity Sidecar Aux Pane (ANTIGRAVITY_SIDECAR_WEB_PORT + ANTIGRAVITY_SIDECAR_UI_TOKEN + /preload.js)
 * 2) Standalone local web dashboard (--port 18799, binds 127.0.0.1 only)
 * Uses fs.watch + 250ms byte-offset active tailing + Server-Sent Events (/api/stream) for ~50-250ms live updates.
 */
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { appendFileSync, existsSync, mkdirSync, readFileSync, realpathSync, watch } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createProfileStore } from './profiles.mjs';
import { createRunnerBridge } from './runner_bridge.mjs';
import { renderDashboardHtml } from './ui.mjs';

const THIS_DIR = dirname(fileURLToPath(import.meta.url));

function appendServerLog(level, msg, env = process.env) {
  try {
    const appData = env.ANTIGRAVITY_APP_DATA_DIR || join(homedir(), '.gemini', 'antigravity');
    const dir = join(appData, 'plugin_data', 'agy-codex-relay-dashboard');
    mkdirSync(dir, { recursive: true });
    appendFileSync(join(dir, 'server.log'), `[${new Date().toISOString()}] [${level}] ${msg}\n`, 'utf8');
  } catch {}
}

function readPluginVersion() {
  try {
    const p = join(THIS_DIR, '..', '..', 'plugin.json');
    return JSON.parse(readFileSync(p, 'utf8')).version || '1.0.0';
  } catch {
    return '1.0.0';
  }
}

function findPreloadJs(env = process.env) {
  const candidates = [
    env.ANTIGRAVITY_APP_DATA_DIR && join(env.ANTIGRAVITY_APP_DATA_DIR, 'lib', 'node_modules', 'sidecar_sdk', 'preload.js'),
    join(homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'preload.js'),
  ].filter(Boolean);
  for (const p of candidates) {
    if (existsSync(p)) {
      try { return readFileSync(p, 'utf8'); } catch {}
    }
  }
  return '';
}

function readJsonBody(req, maxBytes = 4 * 1024 * 1024) {
  return new Promise((resolvePromise, reject) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk;
      if (raw.length > maxBytes) {
        reject(new Error('请求体过大'));
        req.destroy();
      }
    });
    req.on('end', () => {
      if (!raw.trim()) { resolvePromise({}); return; }
      try { resolvePromise(JSON.parse(raw)); }
      catch { reject(new Error('JSON 格式无效')); }
    });
    req.on('error', reject);
  });
}

function sendJson(res, status, obj) {
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(JSON.stringify(obj));
}

function getTodaySessionSubdir(codexHome) {
  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  return join(codexHome, 'sessions', String(now.getFullYear()), pad(now.getMonth() + 1), pad(now.getDate()));
}

function createSseHub(store, bridge) {
  const rooms = new Map(); // profileId -> { clients: Set, watchers: FSWatcher[], debounceTimer, tailTimer, pingTimer, lastActiveCount, pushing, pendingForce }

  function closeRoom(profileId) {
    const room = rooms.get(profileId);
    if (!room) return;
    if (room.debounceTimer) clearTimeout(room.debounceTimer);
    if (room.tailTimer) clearTimeout(room.tailTimer);
    if (room.pingTimer) clearInterval(room.pingTimer);
    for (const w of room.watchers) {
      try { w.close(); } catch {}
    }
    rooms.delete(profileId);
  }

  function attachWatchers(profileId, room) {
    for (const w of room.watchers) {
      try { w.close(); } catch {}
    }
    room.watchers = [];
    const profile = store.get(profileId);
    if (!profile?.codexHome) return;

    const dirs = [
      join(profile.codexHome, 'relay_guard'),
      join(profile.codexHome, 'relay_guard', 'runner_workers'),
      join(profile.codexHome, 'sessions'),
      getTodaySessionSubdir(profile.codexHome),
    ];

    const triggerDebounced = (isSessionDir) => {
      if (isSessionDir) bridge.invalidateDirIndex?.(profile.codexHome);
      if (room.debounceTimer) clearTimeout(room.debounceTimer);
      room.debounceTimer = setTimeout(() => {
        room.debounceTimer = null;
        void broadcast(profileId, { force: false });
      }, 40);
    };

    for (const d of dirs) {
      if (!existsSync(d)) continue;
      const isSess = d.includes('sessions');
      try {
        const watcher = watch(d, { persistent: false }, () => triggerDebounced(isSess));
        watcher.on('error', () => {});
        room.watchers.push(watcher);
      } catch {}
    }
  }

  function scheduleTail(profileId, room) {
    if (room.tailTimer) clearTimeout(room.tailTimer);
    if (room.clients.size === 0) return;
    // 250ms byte-offset incremental tail when tasks are running (bypasses Windows NTFS fs.watch lag), 1200ms when idle
    const delayMs = room.lastActiveCount > 0 ? 250 : 1200;
    room.tailTimer = setTimeout(async () => {
      room.tailTimer = null;
      await broadcast(profileId, { force: false });
      if (rooms.get(profileId) === room && room.clients.size > 0) {
        scheduleTail(profileId, room);
      }
    }, delayMs);
    room.tailTimer.unref?.();
  }

  async function broadcast(profileId, { force = false, forceClient = null } = {}) {
    const room = rooms.get(profileId);
    if (!room || room.clients.size === 0) return;
    if (room.pushing && !forceClient) {
      if (force) room.pendingForce = true;
      return;
    }
    room.pushing = true;
    try {
      const profile = store.get(profileId);
      if (!profile) return;
      const state = await bridge.collectState(profile, { force, waitSlow: false });
      const prevActive = room.lastActiveCount;
      room.lastActiveCount = Number(state.counts?.active || 0);
      // Re-attach watchers if active tasks started (today's YYYY/MM/DD session folder may have just been created)
      if (room.lastActiveCount > 0 && prevActive === 0) {
        attachWatchers(profileId, room);
      }
      const payload = `event: state\ndata: ${JSON.stringify(state)}\n\n`;
      const targets = forceClient ? [forceClient] : [...room.clients];
      for (const client of targets) {
        if (client.res.destroyed || client.res.writableEnded) {
          room.clients.delete(client);
          continue;
        }
        if (!force && !forceClient && client.lastSig === state.sig) continue;
        client.lastSig = state.sig;
        try {
          client.res.write(payload);
        } catch {
          room.clients.delete(client);
        }
      }
      if (room.clients.size === 0) {
        closeRoom(profileId);
      }
    } catch {
      // Ignore transient disk read errors during active writes
    } finally {
      room.pushing = false;
      if (room.pendingForce) {
        room.pendingForce = false;
        void broadcast(profileId, { force: true });
      }
    }
  }

  function subscribe(profileId, req, res) {
    let room = rooms.get(profileId);
    const client = { res, lastSig: '' };
    const onClose = () => {
      const r = rooms.get(profileId);
      if (!r) return;
      r.clients.delete(client);
      if (r.clients.size === 0) closeRoom(profileId);
    };
    req.on('close', onClose);
    res.on('error', onClose);

    try {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
      });
      res.write(': connected\n\n');
    } catch {
      return;
    }

    if (!room) {
      room = {
        clients: new Set(),
        watchers: [],
        debounceTimer: null,
        tailTimer: null,
        pingTimer: null,
        lastActiveCount: 0,
        pushing: false,
        pendingForce: false,
      };
      rooms.set(profileId, room);
      attachWatchers(profileId, room);
      room.pingTimer = setInterval(() => {
        for (const c of [...room.clients]) {
          if (c.res.destroyed || c.res.writableEnded) {
            room.clients.delete(c);
            continue;
          }
          try { c.res.write(': ping\n\n'); } catch { room.clients.delete(c); }
        }
        if (room.clients.size === 0) closeRoom(profileId);
      }, 15000);
      room.pingTimer.unref?.();
    }

    room.clients.add(client);

    // Push immediate initial snapshot (<25ms) and start adaptive tail loop
    void broadcast(profileId, { force: false, forceClient: client }).then(() => {
      if (rooms.get(profileId) === room && room.clients.size > 0) {
        scheduleTail(profileId, room);
      }
    });
  }

  function closeAll() {
    for (const [profileId, room] of [...rooms.entries()]) {
      for (const c of room.clients) {
        try { c.res.end(); } catch {}
      }
      closeRoom(profileId);
    }
  }

  return { subscribe, broadcast, closeAll };
}

export function createDashboardServer({
  port = 0,
  token = '',
  mode = 'standalone',
  storePath,
  env = process.env,
  bridge: injectedBridge,
} = {}) {
  const version = readPluginVersion();
  const preloadJs = findPreloadJs(env);
  const store = createProfileStore(storePath, env);
  let sseHub = null;
  const bridge = injectedBridge || createRunnerBridge(env, {
    onSlowUpdate: (profileId) => {
      sseHub?.broadcast(profileId, { force: false });
    },
  });
  sseHub = createSseHub(store, bridge);
  const cleanToken = String(token || '').trim() || randomBytes(20).toString('hex');

  function isAuthorized(req, url) {
    const rawHeader = req.headers['x-sidecar-token'];
    const provided = String((Array.isArray(rawHeader) ? rawHeader[0] : rawHeader) || url.searchParams.get('token') || '');
    const a = Buffer.from(provided, 'utf8');
    const b = Buffer.from(cleanToken, 'utf8');
    if (a.length !== b.length || a.length === 0) return false;
    return timingSafeEqual(a, b);
  }

  const server = createServer(async (req, res) => {
    const hostPort = server.address()?.port || port || 80;
    const url = new URL(req.url || '/', `http://127.0.0.1:${hostPort}`);
    const pathname = url.pathname;

    try {
      if (req.method === 'GET' && pathname === '/preload.js') {
        res.writeHead(200, { 'Content-Type': 'application/javascript; charset=utf-8' });
        res.end(preloadJs);
        return;
      }
      if (req.method === 'GET' && pathname === '/healthz') {
        sendJson(res, 200, { ok: true, mode, version, sse: true });
        return;
      }
      if (req.method === 'GET' && pathname === '/') {
        const html = renderDashboardHtml({
          version,
          mode,
          uiToken: mode === 'standalone' ? cleanToken : '',
          includePreload: mode === 'sidecar',
        });
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
        res.end(html);
        return;
      }

      if (pathname.startsWith('/api/')) {
        if (!isAuthorized(req, url)) {
          sendJson(res, 401, { error: 'unauthorized' });
          return;
        }

        if (req.method === 'GET' && pathname === '/api/stream') {
          const profile = store.get(url.searchParams.get('profileId') || '');
          if (!profile) {
            sendJson(res, 404, { error: '未找到对应调度目录配置' });
            return;
          }
          sseHub.subscribe(profile.id, req, res);
          return;
        }
        if (req.method === 'GET' && pathname === '/api/profiles') {
          sendJson(res, 200, store.list());
          return;
        }
        if (req.method === 'POST' && pathname === '/api/profiles/active') {
          const body = await readJsonBody(req, 8192);
          sendJson(res, 200, store.setActive(String(body.profileId || '')));
          return;
        }
        if (req.method === 'POST' && pathname === '/api/profiles') {
          const body = await readJsonBody(req, 32768);
          const pInput = body.profile || {};
          const prevProfile = pInput.id ? store.get(pInput.id) : null;
          if (body.initDir && pInput.codexHome) {
            bridge.initIsolatedProfile({
              codexHome: pInput.codexHome,
              envKeyName: pInput.envKeyName || 'PIRTEN_API_KEY',
            });
          }
          const saved = store.upsert(pInput, { setActive: Boolean(body.setActive) });
          const nextProfile = store.get(pInput.id || saved.activeProfileId);
          let watchReload = { reloaded: false };
          if (nextProfile && nextProfile.codexHome) {
            try {
              watchReload = await bridge.hotReloadWatchIfRunning(prevProfile, nextProfile);
            } catch (reloadErr) {
              watchReload = { reloaded: false, error: reloadErr?.message || String(reloadErr) };
            }
          }
          bridge.invalidateCache();
          void sseHub.broadcast(saved.activeProfileId, { force: true });
          sendJson(res, 200, { ...saved, watchReload });
          return;
        }
        if (req.method === 'DELETE' && pathname.startsWith('/api/profiles/')) {
          const id = decodeURIComponent(pathname.slice('/api/profiles/'.length));
          const saved = store.remove(id);
          bridge.invalidateCache(id);
          sendJson(res, 200, saved);
          return;
        }
        if (req.method === 'GET' && pathname === '/api/state') {
          const profileId = url.searchParams.get('profileId') || '';
          const force = url.searchParams.get('force') === '1';
          const waitSlow = url.searchParams.get('waitSlow') === '1';
          const profile = store.get(profileId);
          const state = await bridge.collectState(profile, { force, waitSlow });
          sendJson(res, 200, state);
          return;
        }

        if (req.method === 'POST') {
          const body = await readJsonBody(req);
          const profile = store.get(String(body.profileId || ''));
          if (!profile) {
            sendJson(res, 404, { error: '未找到对应调度目录配置' });
            return;
          }
          if (pathname === '/api/watch/start') {
            const out = await bridge.startWatch(profile);
            void sseHub.broadcast(profile.id, { force: true });
            sendJson(res, 200, out);
            return;
          }
          if (pathname === '/api/watch/pause') {
            const out = await bridge.pauseWatch(profile);
            void sseHub.broadcast(profile.id, { force: true });
            sendJson(res, 200, out);
            return;
          }
          if (pathname === '/api/watch/resume-dispatch') {
            const out = await bridge.resumeDispatch(profile);
            void sseHub.broadcast(profile.id, { force: true });
            sendJson(res, 200, out);
            return;
          }
          if (pathname === '/api/watch/stop-graceful') {
            const out = await bridge.stopWatchGraceful(profile);
            void sseHub.broadcast(profile.id, { force: true });
            sendJson(res, 200, out);
            return;
          }
          if (pathname === '/api/breaker/reset') {
            const out = await bridge.resetBreaker(profile);
            void sseHub.broadcast(profile.id, { force: true });
            sendJson(res, 200, out);
            return;
          }
          if (pathname === '/api/doctor') {
            sendJson(res, 200, await bridge.runDoctor(profile));
            return;
          }
          if (pathname === '/api/tasks/validate') {
            const targetSave = body.saveToPath
              ? String(body.saveToPath).trim()
              : (body.rawJson ? (profile.tasksPath || join(dirname(profile.codexHome), 'tasks.json')) : '');
            const resObj = await bridge.validateTasks(profile, {
              rawJson: String(body.rawJson || ''),
              saveToPath: targetSave,
            });
            if (resObj.ok && resObj.savedPath && resObj.savedPath !== profile.tasksPath) {
              store.upsert({ ...profile, tasksPath: resObj.savedPath }, { setActive: true });
            }
            if (resObj.ok) void sseHub.broadcast(profile.id, { force: true });
            sendJson(res, 200, resObj);
            return;
          }
          if (pathname === '/api/report/export') {
            sendJson(res, 200, await bridge.exportAcceptanceReport(profile));
            return;
          }
        }
      }

      sendJson(res, 404, { error: 'not_found' });
    } catch (err) {
      sendJson(res, 400, { error: err?.message || String(err) });
    }
  });

  server.on('clientError', (_err, socket) => {
    try {
      if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\n\r\n');
    } catch {}
    try { socket.destroy(); } catch {}
  });

  return {
    server,
    token: cleanToken,
    store,
    bridge,
    sseHub,
    listen(listenPort = port) {
      return new Promise((resolvePromise, reject) => {
        server.once('error', reject);
        server.listen(listenPort, '127.0.0.1', () => {
          server.removeListener('error', reject);
          const addr = server.address();
          resolvePromise({ port: addr.port, url: `http://127.0.0.1:${addr.port}/` });
        });
      });
    },
    close() {
      sseHub.closeAll();
      return new Promise(resolvePromise => server.close(() => resolvePromise()));
    },
  };
}

function parseCliArgs(argv) {
  const out = { port: 0, standalone: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--port' && argv[i + 1]) {
      out.port = Number.parseInt(argv[++i], 10) || 0;
      out.standalone = true;
    } else if (a === '--standalone') {
      out.standalone = true;
    }
  }
  return out;
}

const isDirectRun = (() => {
  if (!process.argv[1]) return false;
  const norm = (p) => {
    try { return realpathSync(resolve(p)).toLowerCase(); } catch { return resolve(p).toLowerCase(); }
  };
  return norm(fileURLToPath(import.meta.url)) === norm(process.argv[1]);
})();
if (isDirectRun) {
  const cli = parseCliArgs(process.argv.slice(2));
  const sidecarPort = Number(process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || 0);
  const sidecarToken = String(process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN || '').trim();
  const isSidecar = !cli.standalone && Number.isInteger(sidecarPort) && sidecarPort > 0;
  const listenPort = isSidecar ? sidecarPort : (cli.port || 18799);
  const mode = isSidecar ? 'sidecar' : 'standalone';

  const app = createDashboardServer({
    port: listenPort,
    token: isSidecar ? sidecarToken : '',
    mode,
    env: process.env,
  });

  process.on('uncaughtException', (err) => {
    appendServerLog('uncaughtException', err?.stack || String(err));
  });
  process.on('unhandledRejection', (reason) => {
    appendServerLog('unhandledRejection', reason?.stack || String(reason));
  });

  app.listen(listenPort).then(({ port, url }) => {
    appendServerLog('info', `ready mode=${mode} url=${url} port=${port} pid=${process.pid}`);
    try { console.log(`[relay-dashboard] ready mode=${mode} url=${url} port=${port}`); } catch {}
  }).catch((err) => {
    if (err && err.code === 'EADDRINUSE' && mode === 'standalone') {
      appendServerLog('info', `port ${listenPort} already in use; exiting duplicate standalone launcher`);
      process.exit(0);
    }
    appendServerLog('fatal', `failed to start: ${err?.message || String(err)}`);
    try { console.error(`[relay-dashboard] failed to start: ${err.message}`); } catch {}
    process.exit(1);
  });

  const shutdown = () => {
    app.close().finally(() => process.exit(0));
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}
