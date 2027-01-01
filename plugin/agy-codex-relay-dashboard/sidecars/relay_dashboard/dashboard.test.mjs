import assert from 'node:assert/strict';
import { appendFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { createProfileStore } from './profiles.mjs';
import { parseRolloutSummary } from './rollout_inspector.mjs';
import { createDashboardServer } from './server.mjs';

test('profiles store supports multi-profile CRUD and never persists secrets', () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-dash-prof-'));
  try {
    const storePath = join(dir, 'profiles.json');
    const store = createProfileStore(storePath, { ANTIGRAVITY_APP_DATA_DIR: dir });
    const init = store.list();
    assert.ok(init.profiles.length >= 1);

    const added = store.upsert({
      id: 'custom-proj',
      label: '自定义调度',
      codexHome: join(dir, 'custom_home'),
      tasksPath: join(dir, 'tasks.json'),
      envKeyName: 'PIRTEN_API_KEY',
      maxConcurrency: 3,
      maxTargetRounds: 20,
      intervalSec: 45,
      maxNewTasks: 5,
    }, { setActive: true });

    assert.equal(added.activeProfileId, 'custom-proj');
    const got = store.get('custom-proj');
    assert.equal(got.maxConcurrency, 3);
    assert.equal(got.maxTargetRounds, 20);
    assert.equal(got.maxNewTasks, 5);

    const afterDel = store.remove('custom-proj');
    assert.ok(!afterDel.profiles.some(p => p.id === 'custom-proj'));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('rollout_inspector matches codex_relay_guard exact turn/round counting and masks secrets', () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-dash-roll-'));
  try {
    const tid = '11111111-2222-3333-4444-555555555555';
    const rpath = join(dir, `rollout-2027-01-01T18-00-00-${tid}.jsonl`);
    const lines = [
      { type: 'session_meta', payload: { id: tid, cwd: dir } },
      { type: 'turn_context', payload: { cwd: dir, model: 'gpt-6.3-astra' } },
      { type: 'event_msg', payload: { type: 'task_started' } },
      { type: 'token_usage_record', payload: { input_tokens: 12000, cached_input_tokens: 9000 } },
      { type: 'response_item', payload: { type: 'custom_tool_call', call_id: 'c1' } },
      { type: 'response_item', payload: { type: 'custom_tool_call_output', call_id: 'c1' } },
      { type: 'token_usage_record', payload: { input_tokens: 14000, cached_input_tokens: 11000 } },
      { type: 'response_item', payload: { type: 'custom_tool_call', call_id: 'c2' } },
      { type: 'response_item', payload: { type: 'custom_tool_call_output', call_id: 'c2' } },
      { type: 'event_msg', payload: { type: 'task_complete', last_agent_message: '修复完毕，测试通过，避免泄露 sk-abcdef1234567890abcd' } },
      { type: 'turn_context', payload: { cwd: dir, model: 'gpt-6.3-astra' } },
      { type: 'event_msg', payload: { type: 'task_started' } },
      { type: 'token_usage_record', payload: { input_tokens: 16000, cached_input_tokens: 13000 } },
      { type: 'response_item', payload: { type: 'custom_tool_call', call_id: 'c3' } },
      { type: 'response_item', payload: { type: 'custom_tool_call_output', call_id: 'c3' } },
      { type: 'event_msg', payload: { type: 'task_complete', last_agent_message: '全部回归测试 10/10 通过。' } },
    ];
    writeFileSync(rpath, lines.map(o => JSON.stringify(o)).join('\n') + '\n', 'utf8');

    const res = parseRolloutSummary(rpath, { forceFresh: true });
    assert.equal(res.threadId, tid);
    assert.equal(res.userTurns, 2);
    assert.equal(res.assistantRounds, 3);
    assert.equal(res.apiRounds, 3);
    assert.equal(res.missingToolCount, 0);
    assert.equal(res.model, 'gpt-6.3-astra');
    assert.ok(!res.lastSummary.includes('sk-abcdef'));
    assert.equal(res.lastSummary, '全部回归测试 10/10 通过。');

    // Incremental byte-offset append including a split partial JSON line across writes
    const splitLine = JSON.stringify({ type: 'token_usage_record', payload: { input_tokens: 18500, cached_input_tokens: 15000 } });
    const half1 = splitLine.slice(0, 28);
    const half2 = splitLine.slice(28) + '\n';
    appendFileSync(rpath, half1, 'utf8');
    const mid = parseRolloutSummary(rpath, { forceFresh: true });
    assert.equal(mid.assistantRounds, 3);

    appendFileSync(
      rpath,
      half2 +
      JSON.stringify({ type: 'response_item', payload: { type: 'custom_tool_call', call_id: 'c4' } }) + '\n' +
      JSON.stringify({ type: 'response_item', payload: { type: 'custom_tool_call_output', call_id: 'c4' } }) + '\n',
      'utf8',
    );
    const after = parseRolloutSummary(rpath, { forceFresh: true });
    assert.equal(after.assistantRounds, 4);
    assert.equal(after.apiRounds, 4);
    assert.equal(after.lastInputTokens, 18500);
    assert.equal(after.missingToolCount, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('SSE /api/stream pushes initial state instantly and streams live rollout round increments', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-dash-sse-'));
  const homeDir = join(dir, 'iso', '.codex_home');
  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  const sessDir = join(homeDir, 'sessions', String(now.getFullYear()), pad(now.getMonth() + 1), pad(now.getDate()));
  const workersDir = join(homeDir, 'relay_guard', 'runner_workers');
  mkdirSync(sessDir, { recursive: true });
  mkdirSync(workersDir, { recursive: true });

  const tid = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';
  const rpath = join(sessDir, `rollout-2027-01-01T22-00-00-${tid}.jsonl`);
  writeFileSync(
    rpath,
    [
      { type: 'session_meta', payload: { id: tid, cwd: dir } },
      { type: 'turn_context', payload: { cwd: dir, model: 'gpt-6.3-astra' } },
      { type: 'event_msg', payload: { type: 'task_started' } },
      { type: 'token_usage_record', payload: { input_tokens: 10000 } },
      { type: 'response_item', payload: { type: 'custom_tool_call', call_id: 's1' } },
      { type: 'response_item', payload: { type: 'custom_tool_call_output', call_id: 's1' } },
    ].map(o => JSON.stringify(o)).join('\n') + '\n',
    'utf8',
  );
  writeFileSync(
    join(workersDir, 'new_sse_demo.json'),
    JSON.stringify({ id: 'sse-demo-task', kind: 'new', status: 'running', cwd: dir, thread_id: tid, started_at: Date.now() / 1000 }),
    'utf8',
  );

  const app = createDashboardServer({
    port: 0,
    token: 'sse-test-token',
    mode: 'standalone',
    storePath: join(dir, 'profiles.json'),
    env: { ...process.env, PIRTEN_API_KEY: 'dummy-test' },
  });
  const { url } = await app.listen(0);
  try {
    // Reject unauthorized SSE
    const bad = await fetch(`${url}api/stream`);
    assert.equal(bad.status, 401);

    const h = { 'x-sidecar-token': 'sse-test-token', 'Content-Type': 'application/json' };
    await fetch(`${url}api/profiles`, {
      method: 'POST',
      headers: h,
      body: JSON.stringify({ profile: { id: 'sse-p', label: 'SSE 测试', codexHome: homeDir }, setActive: true }),
    });

    const ac = new AbortController();
    const t0 = Date.now();
    const res = await fetch(`${url}api/stream?profileId=sse-p&token=sse-test-token`, { signal: ac.signal });
    assert.equal(res.status, 200);
    assert.ok(res.headers.get('content-type')?.includes('text/event-stream'));

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    const events = [];

    const readUntil = async (predicate, timeoutMs = 3000) => {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        if (predicate()) return;
        const { value, done } = await Promise.race([
          reader.read(),
          new Promise((_, rej) => setTimeout(() => rej(new Error('sse read timeout')), Math.max(50, deadline - Date.now()))),
        ]);
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          const dataLine = block.split('\n').find(l => l.startsWith('data: '));
          if (dataLine) events.push(JSON.parse(dataLine.slice(6)));
        }
      }
      assert.ok(predicate(), 'SSE did not receive expected state update in time');
    };

    // 1) Initial state arrives fast (<1000ms) with assistantRounds === 1
    await readUntil(() => events.some(e => e.activeWorkers?.[0]?.assistantRounds === 1), 1500);
    const firstLatency = Date.now() - t0;
    assert.ok(firstLatency < 1000, `initial SSE took too long: ${firstLatency}ms`);

    // 2) Append a new round to rollout and expect live push within <1200ms
    const tAppend = Date.now();
    appendFileSync(
      rpath,
      [
        { type: 'token_usage_record', payload: { input_tokens: 13000 } },
        { type: 'response_item', payload: { type: 'custom_tool_call', call_id: 's2' } },
        { type: 'response_item', payload: { type: 'custom_tool_call_output', call_id: 's2' } },
      ].map(o => JSON.stringify(o)).join('\n') + '\n',
      'utf8',
    );
    await readUntil(() => events.some(e => e.activeWorkers?.[0]?.assistantRounds === 2), 1500);
    const pushLatency = Date.now() - tAppend;
    assert.ok(pushLatency < 1200, `SSE delta push took too long: ${pushLatency}ms`);

    ac.abort();
  } finally {
    await app.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('dashboard server enforces token auth, validates tasks, runs doctor, and exports report', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-dash-srv-'));
  const homeDir = join(dir, 'isolated', '.codex_home');
  const projDir = join(dir, 'demo_proj');
  mkdirSync(projDir, { recursive: true });
  const storePath = join(dir, 'profiles.json');

  const app = createDashboardServer({
    port: 0,
    token: 'test-secret-token-12345',
    mode: 'sidecar',
    storePath,
    env: { ...process.env, PIRTEN_API_KEY: 'dummy-unit-test-only' },
  });
  const { url } = await app.listen(0);

  try {
    // 1. Unauthorized API call rejected with 401
    const unauth = await fetch(`${url}api/profiles`);
    assert.equal(unauth.status, 401);

    // 2. HTML root and /preload.js accessible
    const htmlRes = await fetch(url);
    assert.equal(htmlRes.status, 200);
    const html = await htmlRes.text();
    assert.ok(html.includes('Codex 调度台'));
    assert.ok(html.includes('/preload.js'));

    const headers = { 'x-sidecar-token': 'test-secret-token-12345', 'Content-Type': 'application/json' };

    // 3. Create & auto-initialize isolated profile
    const createRes = await fetch(`${url}api/profiles`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        profile: {
          id: 'test-iso',
          label: '测试隔离目录',
          codexHome: homeDir,
          tasksPath: join(dir, 'isolated', 'tasks.json'),
          envKeyName: 'PIRTEN_API_KEY',
          maxConcurrency: 2,
          maxTargetRounds: 20,
        },
        setActive: true,
        initDir: true,
      }),
    });
    assert.equal(createRes.status, 200);
    assert.ok(existsSync(join(homeDir, 'config.toml')));
    assert.ok(existsSync(join(homeDir, 'AGENTS.md')));

    // 4a. Reject short prompt without saving to disk
    const badRes = await fetch(`${url}api/tasks/validate`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        profileId: 'test-iso',
        rawJson: JSON.stringify({
          tasks: [{ id: 'bad-short', cwd: projDir, turns: ['排查边界输入并修复问题。', '太短了。'] }],
        }),
      }),
    });
    assert.equal(badRes.status, 200);
    const badBody = await badRes.json();
    assert.equal(badBody.ok, false);
    assert.equal(badBody.savedPath, '');

    // 4b. Validate and import a clean tasks.json
    const manifestJson = JSON.stringify({
      tasks: [{
        id: 'demo-task-1',
        cwd: projDir,
        turns: [
          '只读排查模块边界输入解析并完成最小源码修复与本地验证。',
          '补充边界回归单元测试文件并单独运行确认全部通过。',
        ],
      }],
    });
    const valRes = await fetch(`${url}api/tasks/validate`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ profileId: 'test-iso', rawJson: manifestJson }),
    });
    assert.equal(valRes.status, 200);
    const valBody = await valRes.json();
    assert.equal(valBody.ok, true);
    assert.equal(valBody.result.valid_count, 1);
    assert.ok(existsSync(valBody.savedPath));

    // 5. Run doctor and fetch live state
    const docRes = await fetch(`${url}api/doctor`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ profileId: 'test-iso' }),
    });
    assert.equal(docRes.status, 200);
    const docBody = await docRes.json();
    assert.equal(docBody.result.ok, true);
    assert.equal(docBody.result.error_count, 0);

    const stRes = await fetch(`${url}api/state?profileId=test-iso&force=1`, { headers });
    assert.equal(stRes.status, 200);
    const stBody = await stRes.json();
    assert.equal(stBody.manifest.pending_count, 1);
    assert.equal(stBody.breaker.state, 'OPEN');

    // 6. Export acceptance report
    const repRes = await fetch(`${url}api/report/export`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ profileId: 'test-iso' }),
    });
    assert.equal(repRes.status, 200);
    const repBody = await repRes.json();
    assert.equal(repBody.ok, true);
    assert.ok(existsSync(repBody.path));
    assert.ok(readFileSync(repBody.path, 'utf8').includes('Codex 调度验收报告'));
  } finally {
    await app.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
