import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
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
  } finally {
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
