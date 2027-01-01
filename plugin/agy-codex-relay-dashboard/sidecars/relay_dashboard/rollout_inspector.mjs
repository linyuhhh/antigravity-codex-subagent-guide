/**
 * Exact 1:1 rollout round & progress inspector matching codex_relay_guard.py.
 * Supports forceFresh reads to bypass Windows NTFS frozen mtime/size on open log files.
 */
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { basename, join } from 'node:path';

const UUID_RE = /([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;
const ROLLOUT_RE = /^rollout-.*\.jsonl$/i;
const SECRET_MASK_RE = /\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{16,})\b/gi;

const parseCache = new Map(); // filePath -> { size, mtimeMs, data }
const dirIndexCache = new Map(); // sessDir -> { at, files }

export function maskSecrets(text) {
  return String(text || '').replace(SECRET_MASK_RE, '[REDACTED]');
}

function extractMessageText(content) {
  if (typeof content === 'string') return content.trim();
  if (!Array.isArray(content)) return '';
  const parts = [];
  for (const item of content) {
    if (item && typeof item === 'object') {
      const txt = item.text || item.input_text || item.output_text || '';
      if (typeof txt === 'string' && txt.trim()) parts.push(txt.trim());
    }
  }
  return parts.join('\n').trim();
}

function extractErrStr(errVal) {
  if (!errVal) return '';
  if (typeof errVal === 'object') {
    const msg = String(errVal.message || '').trim();
    const cei = errVal.codex_error_info;
    let ceiStr = '';
    if (cei && typeof cei === 'object') {
      ceiStr = Object.entries(cei)
        .filter(([, v]) => Boolean(v))
        .map(([k, v]) => `${k}:${v}`)
        .join(' ');
    } else if (cei) {
      ceiStr = String(cei).trim();
    }
    const joined = [msg, ceiStr].filter(Boolean).join(' | ').trim();
    if (joined) return joined;
    if (Object.values(errVal).some(Boolean)) return JSON.stringify(errVal);
    return '';
  }
  return String(errVal).trim();
}

export function parseRolloutSummary(filePath, { forceFresh = false } = {}) {
  let st;
  try {
    st = statSync(filePath);
  } catch {
    return null;
  }
  if (!st.isFile()) return null;

  if (!forceFresh) {
    const cached = parseCache.get(filePath);
    if (cached && cached.size === st.size && cached.mtimeMs === st.mtimeMs) {
      return cached.data;
    }
  }

  let raw;
  try {
    raw = readFileSync(filePath, 'utf8');
  } catch {
    return null;
  }

  let threadId = '';
  let cwd = '';
  let model = '';
  let isSubagent = false;
  let turnContextCount = 0;
  let userMsgEventCount = 0;
  let topTokenUsageCount = 0;
  let eventTokenCountUnique = 0;
  let lastTotalTokens = -1;
  let lastInputTokens = 0;
  let lastCachedTokens = 0;
  let contextMax = 258400;
  let fallbackToolRounds = 0;
  let inToolBurst = false;
  let lastWasAssistantText = false;
  let taskStarted = 0;
  let taskComplete = 0;
  let failedEmptyTurns = 0;
  let roundsInCurrentTurn = 0;
  let turnHasOutput = false;
  let turnServerProgressed = false;
  let lastSummary = '';
  let lastEvent = '';
  let lastTimestamp = '';
  let firstTimestamp = '';

  const callIds = new Set();
  const currentCalls = new Set();
  const outputIds = new Set();

  const lines = raw.split(/\r?\n/);
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line) continue;
    if (
      !line.includes('"response_item"') &&
      !line.includes('"event_msg"') &&
      !line.includes('"session_meta"') &&
      !line.includes('"turn_context"') &&
      !line.includes('"token_usage_record"')
    ) {
      continue;
    }

    let obj;
    try {
      obj = JSON.parse(line);
    } catch {
      continue;
    }

    if (typeof obj?.timestamp === 'string' && obj.timestamp) {
      if (!firstTimestamp) firstTimestamp = obj.timestamp;
      lastTimestamp = obj.timestamp;
    }

    const t = typeof obj?.type === 'string' ? obj.type : '';
    const p = obj?.payload && typeof obj.payload === 'object' ? obj.payload : {};
    const pt = typeof p.type === 'string' ? p.type : '';
    if (t) lastEvent = pt ? `${t}:${pt}` : t;

    if (t === 'session_meta') {
      if (typeof p.id === 'string' && p.id) threadId = p.id;
      if (typeof p.cwd === 'string' && p.cwd) cwd = p.cwd;
      if (p.source && typeof p.source === 'object' && p.source.subagent) isSubagent = true;
    } else if (t === 'turn_context') {
      turnContextCount += 1;
      inToolBurst = false;
      if (typeof p.cwd === 'string' && p.cwd) cwd = p.cwd;
      if (typeof p.model === 'string' && p.model) model = p.model;
    } else if (t === 'token_usage_record') {
      topTokenUsageCount += 1;
      roundsInCurrentTurn += 1;
      const inp = Number(p.input_tokens || p.last_input_tokens || 0);
      if (inp > 0) lastInputTokens = inp;
      const cached = Number(p.cached_input_tokens || 0);
      if (cached > 0) lastCachedTokens = cached;
      if (taskStarted > 0 && !turnServerProgressed) {
        turnServerProgressed = true;
        for (const id of [...callIds]) {
          if (!currentCalls.has(id)) callIds.delete(id);
        }
        for (const id of [...outputIds]) {
          if (!currentCalls.has(id)) outputIds.delete(id);
        }
      }
    } else if (t === 'event_msg') {
      if (pt === 'task_started') {
        taskStarted += 1;
        currentCalls.clear();
        inToolBurst = false;
        turnHasOutput = false;
        roundsInCurrentTurn = 0;
        turnServerProgressed = false;
      } else if (pt === 'task_complete') {
        taskComplete += 1;
        if (typeof p.last_agent_message === 'string' && p.last_agent_message.trim()) {
          turnHasOutput = true;
          lastSummary = maskSecrets(p.last_agent_message.trim()).slice(0, 260);
        }
        inToolBurst = false;
        const errStr = extractErrStr(p.error);
        if (errStr) {
          if (roundsInCurrentTurn === 0 && !turnHasOutput) failedEmptyTurns += 1;
        } else {
          for (const id of [...callIds]) {
            if (!currentCalls.has(id)) callIds.delete(id);
          }
          for (const id of [...outputIds]) {
            if (!currentCalls.has(id)) outputIds.delete(id);
          }
          if (p.last_agent_message) lastWasAssistantText = true;
        }
      } else if (pt === 'agent_message') {
        turnHasOutput = true;
        lastWasAssistantText = true;
        if (typeof p.message === 'string' && p.message.trim()) {
          lastSummary = maskSecrets(p.message.trim()).slice(0, 260);
        }
      } else if (pt === 'item_completed') {
        const item = p.item && typeof p.item === 'object' ? p.item : {};
        const it = String(item.type || '').toLowerCase();
        if (it === 'agent_message' || it === 'assistant_message' || (it === 'message' && item.role === 'assistant')) {
          turnHasOutput = true;
          lastWasAssistantText = true;
          const txt = extractMessageText(item.content) || String(item.text || '').trim();
          if (txt) lastSummary = maskSecrets(txt).slice(0, 260);
        }
      } else if (pt === 'user_message') {
        userMsgEventCount += 1;
      } else if (pt === 'token_count') {
        const info = p.info && typeof p.info === 'object' ? p.info : null;
        if (info) {
          const cw = Number(info.model_context_window || 0);
          if (cw > 0) contextMax = cw;
          const lastUsage = info.last_token_usage && typeof info.last_token_usage === 'object' ? info.last_token_usage : {};
          const li = Number(lastUsage.input_tokens || 0);
          if (li > 0) {
            lastInputTokens = li;
            lastCachedTokens = Number(lastUsage.cached_input_tokens || 0);
          }
          const totalUsage = info.total_token_usage && typeof info.total_token_usage === 'object' ? info.total_token_usage : {};
          const tt = totalUsage.total_tokens;
          if (Number.isInteger(tt) && tt > 0 && tt !== lastTotalTokens) {
            eventTokenCountUnique += 1;
            lastTotalTokens = tt;
            roundsInCurrentTurn += 1;
            if (taskStarted > 0 && !turnServerProgressed) {
              turnServerProgressed = true;
              for (const id of [...callIds]) {
                if (!currentCalls.has(id)) callIds.delete(id);
              }
              for (const id of [...outputIds]) {
                if (!currentCalls.has(id)) outputIds.delete(id);
              }
            }
          }
        }
      }
    } else if (t === 'response_item') {
      if (
        pt === 'function_call' ||
        pt === 'custom_tool_call' ||
        pt === 'function_call_output' ||
        pt === 'custom_tool_call_output' ||
        pt === 'reasoning' ||
        (pt === 'message' && p.role === 'assistant')
      ) {
        turnHasOutput = true;
      }
      const cid = p.call_id;
      if ((pt === 'function_call' || pt === 'custom_tool_call') && cid) {
        const sCid = String(cid);
        callIds.add(sCid);
        currentCalls.add(sCid);
        if (!inToolBurst) {
          fallbackToolRounds += 1;
          inToolBurst = true;
        }
        lastWasAssistantText = false;
      } else if ((pt === 'function_call_output' || pt === 'custom_tool_call_output') && cid) {
        outputIds.add(String(cid));
        inToolBurst = false;
      } else if (pt === 'message') {
        if (p.role === 'assistant') {
          lastWasAssistantText = true;
          const txt = extractMessageText(p.content);
          if (txt) lastSummary = maskSecrets(txt).slice(0, 260);
        } else if (p.role === 'user') {
          inToolBurst = false;
        }
      }
    }
  }

  if (!threadId) {
    const m = UUID_RE.exec(basename(filePath));
    if (m) threadId = m[1];
  }

  const rawUserTurns = turnContextCount || userMsgEventCount || taskStarted;
  const userTurns = failedEmptyTurns > 0 ? Math.max(0, rawUserTurns - failedEmptyTurns) : rawUserTurns;

  let apiRounds = 0;
  let roundSource = 'response_item_fallback';
  if (topTokenUsageCount > 0) {
    apiRounds = topTokenUsageCount;
    roundSource = 'token_usage_record';
  } else if (eventTokenCountUnique > 0) {
    apiRounds = eventTokenCountUnique;
    roundSource = 'event_msg:token_count';
  } else {
    apiRounds = fallbackToolRounds + (lastWasAssistantText ? 1 : 0);
  }

  let assistantRounds = apiRounds;
  if (fallbackToolRounds > 0) {
    assistantRounds = Math.min(apiRounds, fallbackToolRounds);
    if (assistantRounds < apiRounds) roundSource = `${roundSource}+tool_bursts`;
  }

  let missingToolCount = 0;
  for (const id of callIds) {
    if (!outputIds.has(id)) missingToolCount += 1;
  }

  const data = {
    threadId: threadId.toLowerCase(),
    filePath,
    cwd,
    model,
    isSubagent,
    size: st.size,
    mtimeMs: Math.trunc(st.mtimeMs),
    userTurns,
    assistantRounds,
    apiRounds,
    toolBurstRounds: fallbackToolRounds,
    roundSource,
    missingToolCount,
    lastInputTokens,
    lastCachedTokens,
    contextMax,
    lastSummary,
    lastEvent,
    firstTimestamp,
    lastTimestamp,
    taskComplete,
  };
  parseCache.set(filePath, { size: st.size, mtimeMs: st.mtimeMs, data });
  return data;
}

function walkRollouts(dir, out = []) {
  if (!existsSync(dir)) return out;
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return out;
  }
  for (const ent of entries) {
    const full = join(dir, ent.name);
    if (ent.isDirectory()) {
      walkRollouts(full, out);
    } else if (ent.isFile() && ROLLOUT_RE.test(ent.name)) {
      out.push(full);
    }
  }
  return out;
}

export function scanCodexHomeRollouts(codexHome, { activeThreadIds = new Set(), activeCwds = new Set(), limit = 80 } = {}) {
  if (!codexHome) return new Map();
  const sessDir = join(codexHome, 'sessions');
  const now = Date.now();
  let files;
  const cachedDir = dirIndexCache.get(sessDir);
  if (cachedDir && now - cachedDir.at < 2500) {
    files = cachedDir.files;
  } else {
    files = walkRollouts(sessDir);
    files.sort((a, b) => {
      try {
        return statSync(b).mtimeMs - statSync(a).mtimeMs;
      } catch {
        return 0;
      }
    });
    dirIndexCache.set(sessDir, { at: now, files });
  }

  const byThread = new Map();
  const subset = files.slice(0, limit);
  for (let idx = 0; idx < subset.length; idx++) {
    const f = subset[idx];
    const m = UUID_RE.exec(basename(f));
    const guessTid = m ? m[1].toLowerCase() : '';
    const forceFresh = Boolean(
      (guessTid && activeThreadIds.has(guessTid)) ||
      (activeCwds.size > 0 && idx < 4)
    );
    const parsed = parseRolloutSummary(f, { forceFresh });
    if (!parsed || !parsed.threadId || parsed.isSubagent) continue;
    const prev = byThread.get(parsed.threadId);
    if (!prev || parsed.assistantRounds > prev.assistantRounds || parsed.mtimeMs > prev.mtimeMs) {
      byThread.set(parsed.threadId, parsed);
    }
  }
  return byThread;
}
