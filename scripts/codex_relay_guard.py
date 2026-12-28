#!/usr/bin/env python3
"""
codex_relay_guard.py
--------------------
中转站 Codex CLI（兼容 0.177.4 ~ 0.180+）高并发调度守护脚本：
  - 精确轮数统计（rollout-*.jsonl 三级兼容，与中转站 1:1 对齐）
  - 20 并发“进行中”三重判定（原子锁 PID + 存活进程命令行 + 未名进程静默保护窗）
  - 单 thread_id 操作系统级原子文件锁（杜绝多路并发抢跑同一个旧会话）
  - 共享总并发槽位规划（plan：进行中占用 + 回补优先 + 剩余开新，错峰抖动）
  - 全局 429 / 403 / 401 熔断器（429 指数退避 + AIMD 自动降并发；403/401 全局硬停机）

纯 Python 3 标准库实现，零第三方依赖，支持 Windows / macOS / Linux。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import time
from typing import Any

# 疑似密钥/凭据特征（仅用于本地预警，绝不打印匹配到的敏感原文）
SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}", re.IGNORECASE),
    re.compile(r"experimental_bearer_token\s*=\s*['\"][^'\"]{12,}['\"]"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----"),
]

# 429 / 403 / 401 错误特征
RE_429 = re.compile(r"(?:http\s*429|\b429\b|too many requests|rate[_ -]?limit)", re.IGNORECASE)
RE_403_401 = re.compile(
    r"(?:http\s*40[13]|\b403\s*forbidden\b|\b401\s*unauthorized\b|永久停用|account.*disabled|invalid[_ ]api[_ ]key|authentication failed)",
    re.IGNORECASE,
)


def resolve_codex_home(codex_home: str | None) -> pathlib.Path:
    if codex_home:
        return pathlib.Path(codex_home).expanduser()
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return pathlib.Path(env_home).expanduser()
    return pathlib.Path.home() / ".codex"


def resolve_sessions_dir(codex_home: str | None) -> pathlib.Path:
    return resolve_codex_home(codex_home) / "sessions"


def resolve_guard_dir(codex_home: str | None) -> pathlib.Path:
    d = resolve_codex_home(codex_home) / "relay_guard"
    d.mkdir(parents=True, exist_ok=True)
    return d


def breaker_path(codex_home: str | None) -> pathlib.Path:
    return resolve_guard_dir(codex_home) / "circuit_breaker.json"


def lock_path(codex_home: str | None, thread_id: str) -> pathlib.Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", thread_id.strip())
    return resolve_guard_dir(codex_home) / f"lock_{safe}.json"


def detect_secret_hits(text: str) -> int:
    if not text:
        return 0
    return sum(1 for pat in SECRET_PATTERNS if pat.search(text))


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            return str(pid) in (res.stdout or "")
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except Exception:
        return False


def get_active_codex_processes() -> list[dict[str, Any]]:
    """跨平台只读检测当前存活的 codex exec/resume 进程及其命令行。"""
    procs: list[dict[str, Any]] = []
    try:
        if os.name == "nt":
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.Name -match '^codex(\\.exe)?$' -or ($_.CommandLine -and $_.CommandLine -match 'codex(\\.exe)?\\s+exec') } | "
                "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=8,
            )
            raw = (res.stdout or "").strip()
            if raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    cmd = str(item.get("CommandLine") or "")
                    if "codex_relay_guard.py" in cmd:
                        continue
                    if "app-server" in cmd and "exec" not in cmd:
                        continue
                    procs.append(
                        {
                            "pid": int(item.get("ProcessId") or 0),
                            "name": str(item.get("Name") or ""),
                            "cmdline": cmd,
                        }
                    )
        else:
            res = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, timeout=6)
            for line in (res.stdout or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                pid_s, cmd = parts
                if "codex_relay_guard.py" in cmd:
                    continue
                if re.search(r"(^|[/\\])codex(\s|$)", cmd) and ("app-server" not in cmd or "exec" in cmd):
                    procs.append({"pid": int(pid_s), "name": "codex", "cmdline": cmd})
    except Exception:
        pass
    return procs


# ---------------- 原子锁（防 20 并发重复认领同一 thread_id） ----------------

def read_active_lock(codex_home: str | None, thread_id: str) -> dict[str, Any] | None:
    lp = lock_path(codex_home, thread_id)
    if not lp.exists():
        return None
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        if is_pid_alive(pid):
            return data
        # 僵尸锁自动清理
        lp.unlink(missing_ok=True)
        return None
    except Exception:
        return None


def acquire_thread_lock(codex_home: str | None, thread_id: str) -> tuple[bool, str]:
    lp = lock_path(codex_home, thread_id)
    existing = read_active_lock(codex_home, thread_id)
    if existing:
        return False, f"已被存活进程 PID={existing.get('pid')} 锁定"
    payload = json.dumps(
        {
            "thread_id": thread_id,
            "pid": os.getpid(),
            "started_at": time.time(),
            "started_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
        ensure_ascii=False,
    )
    try:
        fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return True, ""
    except FileExistsError:
        existing = read_active_lock(codex_home, thread_id)
        return False, f"并发抢锁冲突(PID={existing.get('pid') if existing else 'unknown'})"


def release_thread_lock(codex_home: str | None, thread_id: str) -> None:
    lp = lock_path(codex_home, thread_id)
    try:
        if lp.exists():
            data = json.loads(lp.read_text(encoding="utf-8"))
            if int(data.get("pid") or 0) == os.getpid():
                lp.unlink(missing_ok=True)
    except Exception:
        pass


# ---------------- 全局 429 / 403 熔断器 ----------------

def load_breaker(codex_home: str | None, base_max_concurrency: int = 20) -> dict[str, Any]:
    bp = breaker_path(codex_home)
    default = {
        "state": "OPEN",  # OPEN(正常) | COOLDOWN_429(限流冷却) | HALT_403(致命硬停机)
        "consecutive_429": 0,
        "cooldown_until": 0.0,
        "recommended_max_concurrency": base_max_concurrency,
        "last_reason": "",
        "updated_at": 0.0,
    }
    if not bp.exists():
        return default
    try:
        data = json.loads(bp.read_text(encoding="utf-8"))
        default.update(data)
    except Exception:
        pass

    # 若 429 冷却期已过，自动转为半开恢复（仍保持降速后的并发上限，等成功后再逐步恢复）
    if default["state"] == "COOLDOWN_429" and time.time() >= float(default.get("cooldown_until") or 0):
        default["state"] = "OPEN"
    return default


def save_breaker(codex_home: str | None, state: dict[str, Any]) -> None:
    bp = breaker_path(codex_home)
    state["updated_at"] = time.time()
    state["updated_str"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = bp.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(bp)


def trip_429(codex_home: str | None, reason: str, base_max_concurrency: int = 20) -> dict[str, Any]:
    st = load_breaker(codex_home, base_max_concurrency)
    if st["state"] == "HALT_403":
        return st  # 403 硬停机优先级最高，不被 429 覆盖
    c = int(st.get("consecutive_429") or 0) + 1
    # 指数退避：60s -> 120s -> 240s -> 480s -> 上限 600s + 随机抖动 5~15s
    backoff = min(600, 60 * (2 ** (c - 1))) + random.randint(5, 15)
    cur_cap = int(st.get("recommended_max_concurrency") or base_max_concurrency)
    new_cap = max(2, cur_cap // 2)  # AIMD 乘性减半
    st.update(
        {
            "state": "COOLDOWN_429",
            "consecutive_429": c,
            "cooldown_until": time.time() + backoff,
            "cooldown_until_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + backoff)),
            "recommended_max_concurrency": new_cap,
            "last_reason": reason[:300],
        }
    )
    save_breaker(codex_home, st)
    return st


def trip_403(codex_home: str | None, reason: str) -> dict[str, Any]:
    st = load_breaker(codex_home)
    st.update(
        {
            "state": "HALT_403",
            "cooldown_until": 0.0,
            "recommended_max_concurrency": 0,
            "last_reason": reason[:300],
        }
    )
    save_breaker(codex_home, st)
    return st


def record_success(codex_home: str | None, base_max_concurrency: int = 20) -> dict[str, Any]:
    st = load_breaker(codex_home, base_max_concurrency)
    if st["state"] == "HALT_403":
        return st
    cur_cap = int(st.get("recommended_max_concurrency") or base_max_concurrency)
    # AIMD 加性缓慢恢复（每成功 1 次 +1，最高恢复至目标并发上限）
    st.update(
        {
            "state": "OPEN",
            "consecutive_429": 0,
            "cooldown_until": 0.0,
            "recommended_max_concurrency": min(base_max_concurrency, cur_cap + 1),
        }
    )
    save_breaker(codex_home, st)
    return st


def reset_breaker(codex_home: str | None, base_max_concurrency: int = 20) -> dict[str, Any]:
    st = {
        "state": "OPEN",
        "consecutive_429": 0,
        "cooldown_until": 0.0,
        "recommended_max_concurrency": base_max_concurrency,
        "last_reason": "manual_reset",
    }
    save_breaker(codex_home, st)
    return st


# ---------------- 会话解析与高并发进行中判定 ----------------

def is_session_running(
    codex_home: str | None,
    thread_id: str,
    mtime: float,
    unclosed: bool,
    active_procs: list[dict[str, Any]],
    unnamed_exec_count: int,
    active_grace_sec: int = 300,
) -> tuple[bool, str]:
    """
    20 并发三重精准判定：
      1) 原子锁文件 lock_<thread_id>.json 存在且对应 PID 存活（100% 精准）；
      2) 任意存活 codex 进程命令行包含此 thread_id（100% 精准）；
      3) 仅对尚未在命令行中出现 thread_id 的“未名新建进程”，结合文件热写入窗口判断。
    """
    now = time.time()
    age_sec = max(0.0, now - mtime)

    if thread_id:
        lk = read_active_lock(codex_home, thread_id)
        if lk:
            return True, f"原子锁有效(PID={lk.get('pid')})"
        tid_low = thread_id.lower()
        for pr in active_procs:
            if tid_low in pr.get("cmdline", "").lower():
                return True, f"存活进程 PID={pr['pid']} 命令行匹配此 thread_id"

    if unclosed:
        if unnamed_exec_count > 0 and age_sec <= active_grace_sec:
            return True, f"存在 {unnamed_exec_count} 个未名新建 codex exec 进程且文件 {int(age_sec)}s 前更新(<= {active_grace_sec}s)"
        if age_sec <= 90:
            return True, f"文件仅在 {int(age_sec)}s 前刚写入且回合未闭合(90s 热写入保护)"

    return False, ""


def count_unnamed_exec_procs(active_procs: list[dict[str, Any]]) -> int:
    uuid_pat = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
    n = 0
    for pr in active_procs:
        cmd = pr.get("cmdline", "").lower()
        if "exec" in cmd and not uuid_pat.search(cmd):
            n += 1
    return n


def inspect_rollout(
    path: pathlib.Path,
    codex_home: str | None = None,
    min_user_turns: int = 2,
    min_assistant_rounds: int = 15,
    max_assistant_rounds: int = 100,
    active_procs: list[dict[str, Any]] | None = None,
    unnamed_exec_count: int | None = None,
    active_grace_sec: int = 300,
) -> dict[str, Any]:
    if active_procs is None:
        active_procs = get_active_codex_processes()
    if unnamed_exec_count is None:
        unnamed_exec_count = count_unnamed_exec_procs(active_procs)

    thread_id = ""
    cwd = ""
    turn_context_count = 0
    user_msg_event_count = 0
    top_token_usage_count = 0
    event_token_count_unique = 0
    last_total_tokens: int | None = None
    fallback_tool_rounds = 0
    in_tool_burst = False
    last_was_assistant_text = False
    task_started = 0
    task_complete = 0
    call_ids: set[str] = set()
    output_ids: set[str] = set()
    last_event_type = ""
    secret_hit_lines = 0

    try:
        raw_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError as exc:
        return {
            "file": str(path),
            "error": str(exc),
            "status": "READ_ERROR",
            "qualified": False,
            "resumable": False,
            "running": False,
        }

    for line in raw_lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue

        t = obj.get("type", "")
        p = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        pt = p.get("type", "")
        last_event_type = f"{t}:{pt}" if pt else t

        if t == "session_meta":
            thread_id = p.get("id", thread_id)
            cwd = p.get("cwd", cwd)
        elif t == "turn_context":
            turn_context_count += 1
            in_tool_burst = False
        elif t == "token_usage_record":
            top_token_usage_count += 1
        elif t == "event_msg":
            if pt == "task_started":
                task_started += 1
                in_tool_burst = False
            elif pt == "task_complete":
                task_complete += 1
                in_tool_burst = False
            elif pt == "user_message":
                user_msg_event_count += 1
            elif pt == "token_count":
                info = p.get("info") if isinstance(p.get("info"), dict) else {}
                total_usage = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                tt = total_usage.get("total_tokens")
                if isinstance(tt, int):
                    if tt != last_total_tokens:
                        event_token_count_unique += 1
                        last_total_tokens = tt
                else:
                    event_token_count_unique += 1
        elif t == "response_item":
            cid = p.get("call_id")
            if pt in ("function_call", "custom_tool_call") and cid:
                call_ids.add(str(cid))
                if not in_tool_burst:
                    fallback_tool_rounds += 1
                    in_tool_burst = True
                last_was_assistant_text = False
            elif pt in ("function_call_output", "custom_tool_call_output") and cid:
                output_ids.add(str(cid))
                in_tool_burst = False
            elif pt == "message":
                if p.get("role") == "assistant":
                    last_was_assistant_text = True
                elif p.get("role") == "user":
                    in_tool_burst = False
            if pt in ("message", "function_call_output", "custom_tool_call_output"):
                if detect_secret_hits(line) > 0:
                    secret_hit_lines += 1

    if not thread_id:
        m = re.search(
            r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            path.name,
            re.IGNORECASE,
        )
        if m:
            thread_id = m.group(1)

    user_turns = turn_context_count or user_msg_event_count or task_started
    if top_token_usage_count > 0:
        assistant_rounds = top_token_usage_count
        round_source = "token_usage_record"
    elif event_token_count_unique > 0:
        assistant_rounds = event_token_count_unique
        round_source = "event_msg:token_count"
    else:
        assistant_rounds = fallback_tool_rounds + (1 if last_was_assistant_text else 0)
        round_source = "response_item_fallback"

    missing_tools = sorted(call_ids - output_ids)
    unclosed = (task_started > task_complete) or (task_started > 0 and task_complete == 0)
    mtime = path.stat().st_mtime
    mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))

    running, running_reason = is_session_running(
        codex_home=codex_home,
        thread_id=thread_id,
        mtime=mtime,
        unclosed=unclosed,
        active_procs=active_procs,
        unnamed_exec_count=unnamed_exec_count,
        active_grace_sec=active_grace_sec,
    )
    interrupted = unclosed and not running

    reasons: list[str] = []
    if running:
        reasons.append(f"会话正在运行中({running_reason})")
    else:
        if secret_hit_lines > 0:
            reasons.append(f"疑似命中密钥/凭据({secret_hit_lines}行)")
        if interrupted:
            reasons.append(f"会话中途被掐断(started={task_started},complete={task_complete})")
        if missing_tools:
            reasons.append(f"工具执行结果缺失({len(missing_tools)}个)")
        if user_turns < min_user_turns:
            reasons.append(f"用户有效轮数不足({user_turns}<{min_user_turns})")
        if assistant_rounds < min_assistant_rounds:
            reasons.append(
                f"助手回复轮数不足({assistant_rounds}<{min_assistant_rounds},差{min_assistant_rounds - assistant_rounds}轮)"
            )
        if assistant_rounds > max_assistant_rounds:
            reasons.append(f"超出上限({assistant_rounds}>{max_assistant_rounds})")

    if running:
        status = "RUNNING"
        resumable = False
        advice = "该会话正在执行中！占 1 个并发槽位，严禁重入 resume 或强杀进程。"
    elif secret_hit_lines > 0:
        status = "SECRET_TAINTED"
        resumable = False
        advice = "命中疑似密钥/凭据泄露，请勿续跑；清理项目敏感文件后新开会话。"
    elif len(reasons) == 0:
        status = "OK"
        resumable = False
        advice = "已达标合格，建议封存；新独立需求请开新会话。"
    elif interrupted or missing_tools:
        status = "INTERRUPTED_RESUMABLE"
        resumable = bool(thread_id)
        advice = (
            f"进程已退出但未完整收尾(缺工具={len(missing_tools)})：可原地 resume 试救一次；"
            "若中转站拒收不闭合历史则跳过，并调大超时防再次强杀。"
        )
    else:
        status = "NEED_RESUME"
        resumable = bool(thread_id)
        gap = max(0, min_assistant_rounds - assistant_rounds)
        advice = f"冷静期未满标：优先占用空闲并发槽位原地 resume 补足 >= {max(gap + 2, 2)} 轮真实测试/验证。"

    return {
        "file": str(path),
        "mtime": mtime,
        "mtime_str": mtime_str,
        "idle_seconds": int(max(0.0, time.time() - mtime)),
        "thread_id": thread_id,
        "cwd": cwd,
        "user_turns": user_turns,
        "assistant_rounds": assistant_rounds,
        "round_source": round_source,
        "task_started": task_started,
        "task_complete": task_complete,
        "running": running,
        "running_reason": running_reason,
        "interrupted": interrupted,
        "missing_tool_count": len(missing_tools),
        "secret_hit_lines": secret_hit_lines,
        "last_event": last_event_type,
        "status": status,
        "qualified": status == "OK",
        "resumable": resumable,
        "reasons": reasons,
        "advice": advice,
    }


def find_rollouts(sessions_dir: pathlib.Path, hours: float) -> list[pathlib.Path]:
    if not sessions_dir.exists():
        return []
    cutoff = time.time() - hours * 3600.0 if hours > 0 else 0.0
    files = [p for p in sessions_dir.rglob("rollout-*.jsonl") if p.is_file() and p.stat().st_mtime >= cutoff]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def find_by_thread_id(sessions_dir: pathlib.Path, thread_id: str) -> pathlib.Path | None:
    if not sessions_dir.exists():
        return None
    needle = thread_id.strip().lower()
    direct = [p for p in sessions_dir.rglob(f"*{needle}*.jsonl") if p.is_file()]
    if direct:
        direct.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return direct[0]
    for p in find_rollouts(sessions_dir, hours=72):
        info = inspect_rollout(p, active_procs=[], unnamed_exec_count=0)
        if info.get("thread_id", "").lower() == needle:
            return p
    return None


# ---------------- 子命令 ----------------

def cmd_scan(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    active_procs = get_active_codex_processes()
    unnamed_cnt = count_unnamed_exec_procs(active_procs)
    files = find_rollouts(sessions_dir, args.hours)
    records = [
        inspect_rollout(
            p,
            codex_home=args.codex_home,
            min_user_turns=args.min_user_turns,
            min_assistant_rounds=args.min_assistant_rounds,
            active_procs=active_procs,
            unnamed_exec_count=unnamed_cnt,
            active_grace_sec=args.active_grace_sec,
        )
        for p in files
    ]
    if args.only_unqualified:
        records = [r for r in records if not r.get("qualified")]
    if args.skip_running:
        records = [r for r in records if not r.get("running")]

    if args.json:
        print(
            json.dumps(
                {
                    "sessions_dir": str(sessions_dir),
                    "active_codex_process_count": len(active_procs),
                    "unnamed_exec_count": unnamed_cnt,
                    "count": len(records),
                    "records": records,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(
        f"扫描目录: {sessions_dir} (近 {args.hours:g} 小时, 共 {len(records)} 条, "
        f"存活 codex 进程: {len(active_procs)})"
    )
    for r in records:
        print(
            f"[{r['status']}] {r['mtime_str']} (静默{r['idle_seconds']}s) | thread={r['thread_id']} | "
            f"用户={r['user_turns']}轮 助手={r['assistant_rounds']}轮({r['round_source']}) | "
            f"运行中={r['running']} 中断={r['interrupted']} 缺工具={r['missing_tool_count']}"
        )
        if r["reasons"]:
            print(f"   原因: {'; '.join(r['reasons'])}")
        print(f"   建议: {r['advice']}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    """高并发调度规划：在 max-concurrency 总上限下，结合熔断器、正在运行占用，优先安排回补，再算可新开槽位。"""
    sessions_dir = resolve_sessions_dir(args.codex_home)
    brk = load_breaker(args.codex_home, args.max_concurrency)
    active_procs = get_active_codex_processes()
    unnamed_cnt = count_unnamed_exec_procs(active_procs)
    files = find_rollouts(sessions_dir, args.hours)
    records = [
        inspect_rollout(
            p,
            codex_home=args.codex_home,
            min_user_turns=args.min_user_turns,
            min_assistant_rounds=args.min_assistant_rounds,
            active_procs=active_procs,
            unnamed_exec_count=unnamed_cnt,
            active_grace_sec=args.active_grace_sec,
        )
        for p in files
    ]

    running_list = [r for r in records if r["status"] == "RUNNING"]
    active_slots = max(len(running_list), len(active_procs))
    effective_cap = min(args.max_concurrency, int(brk.get("recommended_max_concurrency") or args.max_concurrency))

    # 回补优先级：先补无缺失工具的 NEED_RESUME（越接近 15 轮越先救），再试救 INTERRUPTED_RESUMABLE
    need_resume = sorted(
        [r for r in records if r["status"] == "NEED_RESUME"],
        key=lambda r: (-r["assistant_rounds"], r["mtime"]),
    )
    interrupted = sorted(
        [r for r in records if r["status"] == "INTERRUPTED_RESUMABLE"],
        key=lambda r: (r["missing_tool_count"], -r["assistant_rounds"]),
    )
    candidates = need_resume + interrupted

    if brk["state"] == "HALT_403":
        free_slots = 0
        dispatch_resumes: list[dict[str, Any]] = []
        new_session_slots = 0
        exit_code = 8
    elif brk["state"] == "COOLDOWN_429":
        free_slots = 0
        dispatch_resumes = []
        new_session_slots = 0
        exit_code = 7
    else:
        free_slots = max(0, effective_cap - active_slots)
        dispatch_resumes = candidates[:free_slots]
        new_session_slots = max(0, free_slots - len(dispatch_resumes))
        exit_code = 0

    result = {
        "breaker": brk,
        "requested_max_concurrency": args.max_concurrency,
        "effective_max_concurrency": effective_cap,
        "active_slots": active_slots,
        "free_slots": free_slots,
        "stagger_delay_sec": [1.5, 3.0],
        "running_threads": [r["thread_id"] for r in running_list],
        "dispatch_resume_queue": [
            {
                "thread_id": r["thread_id"],
                "cwd": r["cwd"],
                "status": r["status"],
                "user_turns": r["user_turns"],
                "assistant_rounds": r["assistant_rounds"],
                "missing_tool_count": r["missing_tool_count"],
            }
            for r in dispatch_resumes
        ],
        "deferred_resume_count": max(0, len(candidates) - len(dispatch_resumes)),
        "allow_new_session_slots": new_session_slots,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"熔断器={brk['state']} | 并发上限={effective_cap}/{args.max_concurrency} | "
            f"进行中占槽={active_slots} | 可用空槽={free_slots}"
        )
        if brk["state"] == "HALT_403":
            print(f"!!! 全局 403/401 硬停机：禁止一切新开与回补！原因: {brk.get('last_reason')}")
            print("    处理完账号/Key 问题后执行: python codex_relay_guard.py breaker --reset")
        elif brk["state"] == "COOLDOWN_429":
            wait_left = max(0, int(float(brk.get("cooldown_until") or 0) - time.time()))
            print(f"!!! 429 限流冷却中（剩余 {wait_left}s，并发已自动降为 {effective_cap}），暂停派发，正在跑的任务勿强杀。")
        else:
            print(f"优先回补数={len(dispatch_resumes)}（排队延后 {result['deferred_resume_count']}） | 剩余可新开会话槽位={new_session_slots}")
            print("提示：并发拉起多个任务时，每个间隔随机错峰 1.5~3.0 秒以防触发 429。")
            for item in dispatch_resumes:
                print(
                    f"  -> [优先回补] {item['thread_id']} ({item['status']}, "
                    f"用户={item['user_turns']} 助手={item['assistant_rounds']}, cwd={item['cwd']})"
                )
    return exit_code


def cmd_check(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    path = find_by_thread_id(sessions_dir, args.thread_id)
    if not path:
        out = {"found": False, "thread_id": args.thread_id, "sessions_dir": str(sessions_dir)}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"未找到 thread_id={args.thread_id}")
        return 4

    r = inspect_rollout(
        path,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
    )
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(
            f"[{r['status']}] thread={r['thread_id']} | 用户={r['user_turns']}轮 | "
            f"助手={r['assistant_rounds']}轮({r['round_source']}) | 运行中={r['running']} | "
            f"中断={r['interrupted']} | 缺工具={r['missing_tool_count']}"
        )
        if r["reasons"]:
            print("原因:", "; ".join(r["reasons"]))
        print("建议:", r["advice"])

    if r["status"] == "OK":
        return 0
    if r["status"] == "RUNNING":
        return 6
    if r["status"] == "SECRET_TAINTED":
        return 3
    return 2


def cmd_breaker(args: argparse.Namespace) -> int:
    if args.reset:
        st = reset_breaker(args.codex_home, args.max_concurrency)
    elif args.trip_429:
        st = trip_429(args.codex_home, args.reason or "manual_trip_429", args.max_concurrency)
    elif args.trip_403:
        st = trip_403(args.codex_home, args.reason or "manual_trip_403")
    else:
        st = load_breaker(args.codex_home, args.max_concurrency)
    print(json.dumps(st, ensure_ascii=False, indent=2))
    if st["state"] == "HALT_403":
        return 8
    if st["state"] == "COOLDOWN_429":
        return 7
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    # 1. 先检查全局 429 / 403 熔断器
    brk = load_breaker(args.codex_home, args.max_concurrency)
    if brk["state"] == "HALT_403":
        print(f"ABORT [HALT_403]: 全局 403/401 硬停机生效中，禁止续跑！原因: {brk.get('last_reason')}", file=sys.stderr)
        return 8
    if brk["state"] == "COOLDOWN_429":
        wait_left = max(0, int(float(brk.get("cooldown_until") or 0) - time.time()))
        print(f"ABORT [COOLDOWN_429]: 全局限流冷却中（剩余 {wait_left}s），请稍后再试。", file=sys.stderr)
        return 7

    # 2. 检查原 thread_id 必须存在（杜绝回补变新开）
    sessions_dir = resolve_sessions_dir(args.codex_home)
    path = find_by_thread_id(sessions_dir, args.thread_id)
    if not path:
        print(f"ERROR: 在 {sessions_dir} 中找不到 thread_id={args.thread_id}，已拒绝执行（防误新开）。", file=sys.stderr)
        return 4

    before = inspect_rollout(
        path,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
    )
    if before["status"] == "RUNNING":
        print(f"ABORT [RUNNING]: thread_id={args.thread_id} 正在运行中（{before['running_reason']}），拒绝并发 resume！", file=sys.stderr)
        return 6
    if before["status"] == "SECRET_TAINTED":
        print(f"ERROR [SECRET_TAINTED]: thread_id={args.thread_id} 命中疑似密钥泄露，禁止续跑。", file=sys.stderr)
        return 3

    codex_bin = args.codex_bin or shutil.which("codex")
    if not codex_bin:
        print("ERROR: 未找到 codex 可执行文件，请通过 --codex-bin 指定路径。", file=sys.stderr)
        return 5

    # 3. 原子抢锁（防 20 并发同时认领同一 thread_id）
    locked, lock_err = acquire_thread_lock(args.codex_home, before["thread_id"])
    if not locked:
        print(f"ABORT [RUNNING]: thread_id={before['thread_id']} {lock_err}，跳过。", file=sys.stderr)
        return 6

    try:
        if args.jitter > 0:
            delay = random.uniform(0.0, args.jitter)
            time.sleep(delay)

        cwd = args.cwd or before.get("cwd") or os.getcwd()
        cmd = [codex_bin, "exec", "-C", cwd, "--skip-git-repo-check"]
        if not args.no_full_access:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        cmd.extend(["resume", before["thread_id"], args.prompt])

        env = os.environ.copy()
        if args.codex_home:
            env["CODEX_HOME"] = str(resolve_codex_home(args.codex_home))

        print(
            f"[resume] 原地续跑 thread={before['thread_id']} "
            f"(当前 用户={before['user_turns']}轮 助手={before['assistant_rounds']}轮, timeout={args.timeout}s)"
        )
        try:
            proc = subprocess.run(cmd, env=env, timeout=args.timeout, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            print(
                f"\n[TIMEOUT] thread={before['thread_id']} 超过 {args.timeout}s 超时退出，请检查日志后决定是否再次 resume。",
                file=sys.stderr,
            )
            return 2

        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if proc.stdout:
            sys.stdout.write(proc.stdout[-2000:])
        if proc.stderr:
            sys.stderr.write(proc.stderr[-2000:])

        # 4. 自动嗅探 403 / 401 / 429 并联动全局熔断器
        if proc.returncode != 0:
            if RE_403_401.search(combined):
                st = trip_403(args.codex_home, f"thread={before['thread_id']} 触发 403/401")
                print(f"\n[HALT_403] 检测到 403/401！已触发全局硬停机，请停止一切派发并人工排查账号/Key。状态={st}", file=sys.stderr)
                return 8
            if RE_429.search(combined):
                st = trip_429(args.codex_home, f"thread={before['thread_id']} 触发 429", args.max_concurrency)
                print(
                    f"\n[COOLDOWN_429] 检测到 429 限流！已全局冷却至 {st.get('cooldown_until_str')}，"
                    f"建议并发自动降至 {st.get('recommended_max_concurrency')}。",
                    file=sys.stderr,
                )
                return 7
        else:
            record_success(args.codex_home, args.max_concurrency)
    finally:
        # 必须在复核 after 状态前先释放自身原子锁，避免把自己误判为 RUNNING
        release_thread_lock(args.codex_home, before["thread_id"])

    after = inspect_rollout(
        path,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
    )
    print(
        f"\n[resume 完成] exit={proc.returncode} | 最新状态=[{after['status']}] "
        f"用户={after['user_turns']}轮 助手={after['assistant_rounds']}轮 "
        f"运行中={after['running']} 中断={after['interrupted']} 缺工具={after['missing_tool_count']}"
    )
    return 0 if after["status"] == "OK" else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="中转站 Codex CLI (0.177.4+) 高并发巡检、原子锁、熔断与回补脚本")
    p.add_argument("--codex-home", default=None, help="指定 CODEX_HOME 目录（默认读取环境变量或 ~/.codex）")
    p.add_argument("--min-user-turns", type=int, default=2, help="最低用户有效轮数（默认 2）")
    p.add_argument("--min-assistant-rounds", type=int, default=15, help="最低助手回复轮数（默认 15）")
    p.add_argument("--max-concurrency", type=int, default=20, help="总并发槽位上限（默认 20，回补与新开共享）")
    p.add_argument("--active-grace-sec", type=int, default=300, help="未名新建进程静默保护秒数（默认 300s）")

    sub = p.add_subparsers(dest="command", required=True)

    ps = sub.add_parser("scan", help="扫描最近 N 小时的全部旧会话")
    ps.add_argument("--hours", type=float, default=24.0, help="回溯小时数（默认 24，0 表示全部）")
    ps.add_argument("--only-unqualified", action="store_true", help="仅显示未达标、进行中或被掐断的会话")
    ps.add_argument("--skip-running", action="store_true", help="跳过正在运行中的会话")
    ps.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ps.set_defaults(func=cmd_scan)

    pp = sub.add_parser("plan", help="计算当前并发槽位：优先回补队列 + 剩余可新开槽位 + 熔断状态")
    pp.add_argument("--hours", type=float, default=24.0, help="扫描待回补会话的小时窗口（默认 24）")
    pp.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pp.set_defaults(func=cmd_plan)

    pc = sub.add_parser("check", help="检查单个 thread_id（0=合格 2=需回补 3=染毒 4=未找到 6=运行中）")
    pc.add_argument("thread_id", help="目标 Codex 会话的 thread_id")
    pc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pc.set_defaults(func=cmd_check)

    pb = sub.add_parser("breaker", help="查看、触发或重置全局 429/403 熔断器")
    pb.add_argument("--reset", action="store_true", help="人工处理完毕后重置熔断器并恢复并发上限")
    pb.add_argument("--trip-429", action="store_true", help="外部检测到 429 时手动触发全局限流冷却与降速")
    pb.add_argument("--trip-403", action="store_true", help="外部检测到 403/401 时手动触发全局硬停机")
    pb.add_argument("--reason", default="", help="触发原因说明")
    pb.set_defaults(func=cmd_breaker)

    pr = sub.add_parser("resume", help="原子锁 + 熔断校验 + 0.177.4 兼容原地回补（杜绝误新开与并发撞流）")
    pr.add_argument("thread_id", help="必须存在的旧会话 thread_id")
    pr.add_argument("--prompt", required=True, help="续跑的真实工程/测试/验收提示词")
    pr.add_argument("--cwd", default=None, help="工作目录（默认自动沿用原会话 cwd）")
    pr.add_argument("--codex-bin", default=None, help="codex 可执行文件路径（默认从 PATH 查找）")
    pr.add_argument("--timeout", type=int, default=1800, help="单次执行总超时秒数（默认 1800s）")
    pr.add_argument("--jitter", type=float, default=2.5, help="启动前随机错峰抖动上限秒数（默认 2.5s，防 429 突发）")
    pr.add_argument("--no-full-access", action="store_true", help="不附加 --dangerously-bypass-approvals-and-sandbox")
    pr.set_defaults(func=cmd_resume)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
