/**
 * Dual-mode HTTP server:
 * 1) Antigravity Sidecar Aux Pane (ANTIGRAVITY_SIDECAR_WEB_PORT + ANTIGRAVITY_SIDECAR_UI_TOKEN + /preload.js)
 * 2) Standalone local web dashboard (--port 18799, binds 127.0.0.1 only)
 */
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createProfileStore } from './profiles.mjs';
import { createRunnerBridge } from './runner_bridge.mjs';
import { renderDashboardHtml } from './ui.mjs';

const THIS_DIR = dirname(fileURLToPath(import.meta.url));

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
  return new Promise((resolve, reject) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk;
      if (raw.length > maxBytes) {
        reject(new Error('请求体过大'));
        req.destroy();
      }
    });
    req.on('end', () => {
      if (!raw.trim()) { resolve({}); return; }
      try { resolve(JSON.parse(raw)); }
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
  const bridge = injectedBridge || createRunnerBridge(env);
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
        sendJson(res, 200, { ok: true, mode, version });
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
          if (body.initDir && pInput.codexHome) {
            bridge.initIsolatedProfile({
              codexHome: pInput.codexHome,
              envKeyName: pInput.envKeyName || 'PIRTEN_API_KEY',
            });
          }
          const saved = store.upsert(pInput, { setActive: Boolean(body.setActive) });
          bridge.invalidateCache();
          sendJson(res, 200, saved);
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
          const profile = store.get(profileId);
          const state = await bridge.collectState(profile, { force });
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
            sendJson(res, 200, await bridge.startWatch(profile));
            return;
          }
          if (pathname === '/api/watch/pause') {
            sendJson(res, 200, await bridge.pauseWatch(profile));
            return;
          }
          if (pathname === '/api/watch/resume-dispatch') {
            sendJson(res, 200, await bridge.resumeDispatch(profile));
            return;
          }
          if (pathname === '/api/watch/stop-graceful') {
            sendJson(res, 200, await bridge.stopWatchGraceful(profile));
            return;
          }
          if (pathname === '/api/breaker/reset') {
            sendJson(res, 200, await bridge.resetBreaker(profile));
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

  return {
    server,
    token: cleanToken,
    store,
    bridge,
    listen(listenPort = port) {
      return new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(listenPort, '127.0.0.1', () => {
          server.removeListener('error', reject);
          const addr = server.address();
          resolve({ port: addr.port, url: `http://127.0.0.1:${addr.port}/` });
        });
      });
    },
    close() {
      return new Promise(resolve => server.close(() => resolve()));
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

  app.listen(listenPort).then(({ port, url }) => {
    console.log(`[relay-dashboard] ready mode=${mode} url=${url} port=${port}`);
  }).catch((err) => {
    console.error(`[relay-dashboard] failed to start: ${err.message}`);
    process.exit(1);
  });

  const shutdown = () => {
    app.close().finally(() => process.exit(0));
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}
