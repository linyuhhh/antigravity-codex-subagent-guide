/**
 * Exact 1:1 incremental rollout round & progress inspector matching codex_relay_guard.py.
 * Uses byte-offset incremental reading (openSync + readSync to true EOF) to achieve <1ms
 * hot updates and bypass Windows NTFS frozen mtime/size on actively written JSONL files.
 */
import { closeSync, existsSync, openSync, readdirSync, readSync, statSync } from 'node:fs';
import { basename, join } from 'node:path';

const UUID_RE = /([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;
const ROLLOUT_RE = /^rollout-.*\.jsonl$/i;
const SECRET_MASK_RE = /\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{16,})\b/gi;
const READ_CHUNK_BYTES = 64 * 1024;

const parseCache = new Map(); // filePath -> { offset, carry, size, mtimeMs, state, data }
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

function createParserState() {
  return {
    threadId: '',
    cwd: '',
    model: '',
    isSubagent: false,
    turnContextCount: 0,
    userMsgEventCount: 0,
    topTokenUsageCount: 0,
    eventTokenCountUnique: 0,
    lastTotalTokens: -1,
    lastInputTokens: 0,
    lastCachedTokens: 0,
    contextMax: 258400,
    fallbackToolRounds: 0,
    inToolBurst: false,
    lastWasAssistantText: false,
    taskStarted: 0,
    taskComplete: 0,
    failedEmptyTurns: 0,
    roundsInCurrentTurn: 0,
    turnHasOutput: false,
    turnServerProgressed: false,
    lastSummary: '',
    lastEvent: '',
    lastTimestamp: '',
    firstTimestamp: '',
    callIds: new Set(),
    currentCalls: new Set(),
    outputIds: new Set(),
  };
}

function feedRolloutLine(s, line) {
  if (!line) return;
  if (
    !line.includes('"response_item"') &&
    !line.includes('"event_msg"') &&
    !line.includes('"session_meta"') &&
    !line.includes('"turn_context"') &&
    !line.includes('"token_usage_record"')
  ) {
    return;
  }

  let obj;
  try {
    obj = JSON.parse(line);
  } catch {
    return;
  }

  if (typeof obj?.timestamp === 'string' && obj.timestamp) {
    if (!s.firstTimestamp) s.firstTimestamp = obj.timestamp;
    s.lastTimestamp = obj.timestamp;
  }

  const t = typeof obj?.type === 'string' ? obj.type : '';
  const p = obj?.payload && typeof obj.payload === 'object' ? obj.payload : {};
  const pt = typeof p.type === 'string' ? p.type : '';
  if (t) s.lastEvent = pt ? `${t}:${pt}` : t;

  if (t === 'session_meta') {
    if (typeof p.id === 'string' && p.id) s.threadId = p.id;
    if (typeof p.cwd === 'string' && p.cwd) s.cwd = p.cwd;
    if (p.source && typeof p.source === 'object' && p.source.subagent) s.isSubagent = true;
  } else if (t === 'turn_context') {
    s.turnContextCount += 1;
    s.inToolBurst = false;
    if (typeof p.cwd === 'string' && p.cwd) s.cwd = p.cwd;
    if (typeof p.model === 'string' && p.model) s.model = p.model;
  } else if (t === 'token_usage_record') {
    s.topTokenUsageCount += 1;
    s.roundsInCurrentTurn += 1;
    const inp = Number(p.input_tokens || p.last_input_tokens || 0);
    if (inp > 0) s.lastInputTokens = inp;
    const cached = Number(p.cached_input_tokens || 0);
    if (cached > 0) s.lastCachedTokens = cached;
    if (s.taskStarted > 0 && !s.turnServerProgressed) {
      s.turnServerProgressed = true;
      for (const id of [...s.callIds]) {
        if (!s.currentCalls.has(id)) s.callIds.delete(id);
      }
      for (const id of [...s.outputIds]) {
        if (!s.currentCalls.has(id)) s.outputIds.delete(id);
      }
    }
  } else if (t === 'event_msg') {
    if (pt === 'task_started') {
      s.taskStarted += 1;
      s.currentCalls.clear();
      s.inToolBurst = false;
      s.turnHasOutput = false;
      s.roundsInCurrentTurn = 0;
      s.turnServerProgressed = false;
    } else if (pt === 'task_complete') {
      s.taskComplete += 1;
      if (typeof p.last_agent_message === 'string' && p.last_agent_message.trim()) {
        s.turnHasOutput = true;
        s.lastSummary = maskSecrets(p.last_agent_message.trim()).slice(0, 260);
      }
      s.inToolBurst = false;
      const errStr = extractErrStr(p.error);
      if (errStr) {
        if (s.roundsInCurrentTurn === 0 && !s.turnHasOutput) s.failedEmptyTurns += 1;
      } else {
        for (const id of [...s.callIds]) {
          if (!s.currentCalls.has(id)) s.callIds.delete(id);
        }
        for (const id of [...s.outputIds]) {
          if (!s.currentCalls.has(id)) s.outputIds.delete(id);
        }
        if (p.last_agent_message) s.lastWasAssistantText = true;
      }
    } else if (pt === 'agent_message') {
      s.turnHasOutput = true;
      s.lastWasAssistantText = true;
      if (typeof p.message === 'string' && p.message.trim()) {
        s.lastSummary = maskSecrets(p.message.trim()).slice(0, 260);
      }
    } else if (pt === 'item_completed') {
      const item = p.item && typeof p.item === 'object' ? p.item : {};
      const it = String(item.type || '').toLowerCase();
      if (it === 'agent_message' || it === 'assistant_message' || (it === 'message' && item.role === 'assistant')) {
        s.turnHasOutput = true;
        s.lastWasAssistantText = true;
        const txt = extractMessageText(item.content) || String(item.text || '').trim();
        if (txt) s.lastSummary = maskSecrets(txt).slice(0, 260);
      }
    } else if (pt === 'user_message') {
      s.userMsgEventCount += 1;
    } else if (pt === 'token_count') {
      const info = p.info && typeof p.info === 'object' ? p.info : null;
      if (info) {
        const cw = Number(info.model_context_window || 0);
        if (cw > 0) s.contextMax = cw;
        const lastUsage = info.last_token_usage && typeof info.last_token_usage === 'object' ? info.last_token_usage : {};
        const li = Number(lastUsage.input_tokens || 0);
        if (li > 0) {
          s.lastInputTokens = li;
          s.lastCachedTokens = Number(lastUsage.cached_input_tokens || 0);
        }
        const totalUsage = info.total_token_usage && typeof info.total_token_usage === 'object' ? info.total_token_usage : {};
        const tt = totalUsage.total_tokens;
        if (Number.isInteger(tt) && tt > 0 && tt !== s.lastTotalTokens) {
          s.eventTokenCountUnique += 1;
          s.lastTotalTokens = tt;
          s.roundsInCurrentTurn += 1;
          if (s.taskStarted > 0 && !s.turnServerProgressed) {
            s.turnServerProgressed = true;
            for (const id of [...s.callIds]) {
              if (!s.currentCalls.has(id)) s.callIds.delete(id);
            }
            for (const id of [...s.outputIds]) {
              if (!s.currentCalls.has(id)) s.outputIds.delete(id);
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
      s.turnHasOutput = true;
    }
    const cid = p.call_id;
    if ((pt === 'function_call' || pt === 'custom_tool_call') && cid) {
      const sCid = String(cid);
      s.callIds.add(sCid);
      s.currentCalls.add(sCid);
      if (!s.inToolBurst) {
        s.fallbackToolRounds += 1;
        s.inToolBurst = true;
      }
      s.lastWasAssistantText = false;
    } else if ((pt === 'function_call_output' || pt === 'custom_tool_call_output') && cid) {
      s.outputIds.add(String(cid));
      s.inToolBurst = false;
    } else if (pt === 'message') {
      if (p.role === 'assistant') {
        s.lastWasAssistantText = true;
        const txt = extractMessageText(p.content);
        if (txt) s.lastSummary = maskSecrets(txt).slice(0, 260);
      } else if (p.role === 'user') {
        s.inToolBurst = false;
      }
    }
  }
}

function buildSummaryFromState(s, filePath, byteOffset, mtimeMs) {
  let tid = s.threadId;
  if (!tid) {
    const m = UUID_RE.exec(basename(filePath));
    if (m) tid = m[1];
  }

  const rawUserTurns = s.turnContextCount || s.userMsgEventCount || s.taskStarted;
  const userTurns = s.failedEmptyTurns > 0 ? Math.max(0, rawUserTurns - s.failedEmptyTurns) : rawUserTurns;

  let apiRounds = 0;
  let roundSource = 'response_item_fallback';
  if (s.topTokenUsageCount > 0) {
    apiRounds = s.topTokenUsageCount;
    roundSource = 'token_usage_record';
  } else if (s.eventTokenCountUnique > 0) {
    apiRounds = s.eventTokenCountUnique;
    roundSource = 'event_msg:token_count';
  } else {
    apiRounds = s.fallbackToolRounds + (s.lastWasAssistantText ? 1 : 0);
  }

  let assistantRounds = apiRounds;
  if (s.fallbackToolRounds > 0) {
    assistantRounds = Math.min(apiRounds, s.fallbackToolRounds);
    if (assistantRounds < apiRounds) roundSource = `${roundSource}+tool_bursts`;
  }

  let missingToolCount = 0;
  for (const id of s.callIds) {
    if (!s.outputIds.has(id)) missingToolCount += 1;
  }

  return {
    threadId: tid.toLowerCase(),
    filePath,
    cwd: s.cwd,
    model: s.model,
    isSubagent: s.isSubagent,
    size: byteOffset,
    mtimeMs: Math.trunc(mtimeMs),
    userTurns,
    assistantRounds,
    apiRounds,
    toolBurstRounds: s.fallbackToolRounds,
    roundSource,
    missingToolCount,
    lastInputTokens: s.lastInputTokens,
    lastCachedTokens: s.lastCachedTokens,
    contextMax: s.contextMax,
    lastSummary: s.lastSummary,
    lastEvent: s.lastEvent,
    firstTimestamp: s.firstTimestamp,
    lastTimestamp: s.lastTimestamp,
    taskComplete: s.taskComplete,
  };
}

function readDeltaBytes(filePath, startOffset) {
  let fd;
  try {
    fd = openSync(filePath, 'r');
    const chunks = [];
    const buf = Buffer.allocUnsafe(READ_CHUNK_BYTES);
    let pos = startOffset;
    let totalRead = 0;
    while (true) {
      const n = readSync(fd, buf, 0, READ_CHUNK_BYTES, pos);
      if (n <= 0) break;
      chunks.push(Buffer.from(buf.subarray(0, n)));
      pos += n;
      totalRead += n;
    }
    return { totalRead, newOffset: pos, text: totalRead > 0 ? Buffer.concat(chunks, totalRead).toString('utf8') : '' };
  } catch {
    return null;
  } finally {
    if (fd !== undefined) {
      try { closeSync(fd); } catch {}
    }
  }
}

export function parseRolloutSummary(filePath, { forceFresh = false } = {}) {
  let st;
  try {
    st = statSync(filePath);
  } catch {
    return null;
  }
  if (!st.isFile()) return null;

  let cached = parseCache.get(filePath);

  // Detect file truncation/replacement and reset incremental parser state
  if (cached && st.size > 0 && st.size < cached.offset) {
    cached = undefined;
    parseCache.delete(filePath);
  }

  // Fast skip for inactive files whose metadata hasn't changed
  if (cached && !forceFresh && cached.size === st.size && cached.mtimeMs === st.mtimeMs) {
    return cached.data;
  }

  const state = cached ? cached.state : createParserState();
  const startOffset = cached ? cached.offset : 0;
  let carry = cached ? cached.carry : '';

  // For forceFresh (active files on Windows NTFS), read directly from last byte offset to true EOF
  const delta = readDeltaBytes(filePath, startOffset);
  if (!delta) return cached ? cached.data : null;

  if (delta.totalRead === 0 && cached) {
    cached.size = st.size;
    cached.mtimeMs = st.mtimeMs;
    return cached.data;
  }

  let consumedBytes = 0;
  if (delta.text) {
    const combined = carry + delta.text;
    const parts = combined.split(/\r?\n/);
    // Keep trailing incomplete fragment (when chunk does not end with \n) in carry for next append
    const endsWithNewline = combined.endsWith('\n');
    const completeLines = endsWithNewline ? parts : parts.slice(0, -1);
    carry = endsWithNewline ? '' : parts[parts.length - 1];
    for (let i = 0; i < completeLines.length; i++) {
      feedRolloutLine(state, completeLines[i]);
    }
    consumedBytes = delta.totalRead;
  }

  const nextOffset = startOffset + consumedBytes;
  const effectiveMtime = Math.max(st.mtimeMs, delta.totalRead > 0 ? Date.now() : 0);
  const data = buildSummaryFromState(state, filePath, nextOffset, effectiveMtime);
  parseCache.set(filePath, {
    offset: nextOffset,
    carry,
    size: st.size,
    mtimeMs: st.mtimeMs,
    state,
    data,
  });
  return data;
}

export function invalidateDirIndex(codexHome) {
  if (!codexHome) {
    dirIndexCache.clear();
    return;
  }
  dirIndexCache.delete(join(codexHome, 'sessions'));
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
