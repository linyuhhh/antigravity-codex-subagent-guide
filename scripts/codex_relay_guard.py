#!/usr/bin/env python3
"""
codex_relay_guard.py
--------------------
中转站 Codex CLI（兼容 0.177.4 ~ 0.180+）会话巡检、进行中保护、精确轮数判定、
中断检测与安全防新开 resume 回补守护脚本。
纯 Python 3 标准库实现，零第三方依赖，支持 Windows / macOS / Linux。

核心能力：
  1. scan   : 扫描最近 N 小时内的全部 rollout-*.jsonl，自动识别：
              - [RUNNING]               正在运行中（进程存活或静默期内，严禁重入/强杀）
              - [OK]                    已达标合格（用户>=2 且 助手>=15 且无中断）
              - [NEED_RESUME]           已结束但不足 15 轮 / 不足 2 用户轮，可原地安全回补
              - [INTERRUPTED_RESUMABLE] 进程已退出但中途被掐断，可尝试原 thread_id 续跑
              - [SECRET_TAINTED]        疑似命中密钥/凭据泄露，严禁续跑
  2. check  : 验收指定 thread_id
              退出码: 0=合格, 2=需原地resume, 3=疑似密钥污染, 4=未找到, 6=正在运行中(禁止操作)
  3. resume : 严格校验原 thread_id 存在、未染毒、且非 RUNNING 后才执行 `codex exec resume`，
              从代码层面杜绝“回补变新开”与“并发撞坏进行中会话”，跑完自动复核最新轮数。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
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


def resolve_sessions_dir(codex_home: str | None) -> pathlib.Path:
    if codex_home:
        return pathlib.Path(codex_home).expanduser() / "sessions"
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return pathlib.Path(env_home).expanduser() / "sessions"
    return pathlib.Path.home() / ".codex" / "sessions"


def detect_secret_hits(text: str) -> int:
    if not text:
        return 0
    return sum(1 for pat in SECRET_PATTERNS if pat.search(text))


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
                    # 排除检测脚本自身和桌面常驻 app-server（仅关注 exec / resume 任务进程）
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
            res = subprocess.run(
                ["ps", "-eo", "pid=,args="],
                capture_output=True,
                text=True,
                timeout=6,
            )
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


def is_session_running(
    thread_id: str,
    mtime: float,
    interrupted_flag: bool,
    active_procs: list[dict[str, Any]],
    active_grace_sec: int = 300,
) -> tuple[bool, str]:
    """
    双保险判断会话是否仍在进行中：
      1) 任意存活 codex exec/resume 进程命令行直接包含此 thread_id；
      2) 会话未闭合(task_started > task_complete) 且 (本机存在活跃 codex exec 进程且文件近 active_grace_sec 秒内更新，
         或文件极近 90 秒内刚被写入)。
    """
    now = time.time()
    age_sec = max(0.0, now - mtime)

    if thread_id:
        tid_low = thread_id.lower()
        for pr in active_procs:
            if tid_low in pr.get("cmdline", "").lower():
                return True, f"检测到存活进程 PID={pr['pid']} 正在执行此 thread_id"

    has_exec_proc = any("exec" in pr.get("cmdline", "").lower() for pr in active_procs)
    if interrupted_flag:
        if has_exec_proc and age_sec <= active_grace_sec:
            return True, f"本机有活跃 codex exec 进程且文件 {int(age_sec)}s 前更新（<= {active_grace_sec}s 保护期）"
        if age_sec <= 90:
            return True, f"文件仅在 {int(age_sec)}s 前刚更新且当前回合未闭合（90s 热写入保护期）"

    return False, ""


def inspect_rollout(
    path: pathlib.Path,
    min_user_turns: int = 2,
    min_assistant_rounds: int = 15,
    max_assistant_rounds: int = 100,
    active_procs: list[dict[str, Any]] | None = None,
    active_grace_sec: int = 300,
) -> dict[str, Any]:
    if active_procs is None:
        active_procs = get_active_codex_processes()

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
                # 兼容 0.177.4：按 total_tokens 变化去重，避免流式心跳重复计轮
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

    # 跨版本兼容（0.177.4 ~ 0.180+）精确计数回退链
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
        thread_id=thread_id,
        mtime=mtime,
        interrupted_flag=unclosed,
        active_procs=active_procs,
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
        advice = "该会话正在执行中！严禁并发执行 resume 或强杀进程，请等待它自然完成后再重新 scan/check。"
    elif secret_hit_lines > 0:
        status = "SECRET_TAINTED"
        resumable = False
        advice = "中转站可能已因凭据泄露作废此会话，请勿继续续跑；清理项目敏感文件后新开会话。"
    elif len(reasons) == 0:
        status = "OK"
        resumable = False
        advice = "已达标合格，建议封存；新独立需求请开新会话。"
    elif interrupted or missing_tools:
        status = "INTERRUPTED_RESUMABLE"
        resumable = bool(thread_id)
        if missing_tools:
            advice = (
                f"进程已退出但有 {len(missing_tools)} 个工具调用未回传结果："
                "可尝试用原 thread_id 执行一次 `resume` 看 CLI 是否能补齐恢复；"
                "若中转站直接报错拒收不闭合历史，则放弃该条并把 runner 超时调至 >=1800s 防止再次强杀。"
            )
        else:
            advice = (
                "进程已退出但回合未正常闭合（无缺失工具调用）："
                "可直接用原 thread_id 执行 `resume` 续跑补完至 >=15 轮。"
            )
    else:
        status = "NEED_RESUME"
        resumable = bool(thread_id)
        gap = max(0, min_assistant_rounds - assistant_rounds)
        advice = (
            f"仍在冷静期内且未满标：必须使用原 thread_id 原地 `resume` "
            f"补完真实工程验证/测试（至少再补 {max(gap + 2, 2)} 轮），严禁新开会话或点撤回。"
        )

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
    files = [
        p
        for p in sessions_dir.rglob("rollout-*.jsonl")
        if p.is_file() and p.stat().st_mtime >= cutoff
    ]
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
        info = inspect_rollout(p, active_procs=[])
        if info.get("thread_id", "").lower() == needle:
            return p
    return None


def cmd_scan(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    active_procs = get_active_codex_processes()
    files = find_rollouts(sessions_dir, args.hours)
    records = [
        inspect_rollout(
            p,
            args.min_user_turns,
            args.min_assistant_rounds,
            active_procs=active_procs,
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
    if not records:
        print("未找到匹配的 Codex 会话记录。")
        return 0

    for r in records:
        print(
            f"[{r['status']}] {r['mtime_str']} (静默{r['idle_seconds']}s) | thread={r['thread_id']} | "
            f"用户={r['user_turns']}轮 助手={r['assistant_rounds']}轮({r['round_source']}) | "
            f"运行中={r['running']} 中断={r['interrupted']} 缺工具={r['missing_tool_count']}"
        )
        if r["reasons"]:
            print(f"   原因: {'; '.join(r['reasons'])}")
        print(f"   建议: {r['advice']}")
        if r["resumable"]:
            cwd_arg = f' -C "{r["cwd"]}"' if r["cwd"] else ""
            print(
                f'   回补命令: codex exec{cwd_arg} --dangerously-bypass-approvals-and-sandbox '
                f'--skip-git-repo-check resume {r["thread_id"]} "<真实测试/验证任务>"'
            )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    path = find_by_thread_id(sessions_dir, args.thread_id)
    if not path:
        out = {"found": False, "thread_id": args.thread_id, "sessions_dir": str(sessions_dir)}
        print(
            json.dumps(out, ensure_ascii=False, indent=2)
            if args.json
            else f"未找到 thread_id={args.thread_id}（目录：{sessions_dir}）"
        )
        return 4

    r = inspect_rollout(
        path,
        args.min_user_turns,
        args.min_assistant_rounds,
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


def cmd_resume(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    path = find_by_thread_id(sessions_dir, args.thread_id)
    if not path:
        print(
            f"ERROR: 在 {sessions_dir} 中找不到 thread_id={args.thread_id}，已拒绝执行（防止误新开会话）。",
            file=sys.stderr,
        )
        return 4

    before = inspect_rollout(
        path,
        args.min_user_turns,
        args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
    )
    if before["status"] == "RUNNING":
        print(
            f"ABORT [RUNNING]: thread_id={args.thread_id} 当前正在运行中（{before['running_reason']}），"
            "已拒绝并发 resume！请等待其自然结束后再重新 check/resume。",
            file=sys.stderr,
        )
        return 6

    if before["status"] == "SECRET_TAINTED":
        print(
            f"ERROR [SECRET_TAINTED]: thread_id={args.thread_id} 命中疑似密钥/凭据泄露，禁止续跑。",
            file=sys.stderr,
        )
        return 3

    codex_bin = args.codex_bin or shutil.which("codex")
    if not codex_bin:
        print("ERROR: 未找到 codex 可执行文件，请通过 --codex-bin 指定路径。", file=sys.stderr)
        return 5

    cwd = args.cwd or before.get("cwd") or os.getcwd()
    # 兼容 Codex CLI 0.177.4 ~ 0.180+：exec 级参数放在 resume 子命令之前
    cmd = [codex_bin, "exec", "-C", cwd, "--skip-git-repo-check"]
    if not args.no_full_access:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    cmd.extend(["resume", before["thread_id"], args.prompt])

    env = os.environ.copy()
    if args.codex_home:
        env["CODEX_HOME"] = str(pathlib.Path(args.codex_home).expanduser())

    print(
        f"[resume] 准备原地续跑 thread={before['thread_id']} "
        f"(当前 用户={before['user_turns']}轮 助手={before['assistant_rounds']}轮, timeout={args.timeout}s)"
    )
    proc = subprocess.run(cmd, env=env, timeout=args.timeout)

    after = inspect_rollout(
        path,
        args.min_user_turns,
        args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
    )
    print(
        f"[resume 完成] exit={proc.returncode} | 最新状态=[{after['status']}] "
        f"用户={after['user_turns']}轮 助手={after['assistant_rounds']}轮 "
        f"运行中={after['running']} 中断={after['interrupted']} 缺工具={after['missing_tool_count']}"
    )
    if after["status"] == "OK":
        return 0
    if after["status"] == "RUNNING":
        return 6
    return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="中转站 Codex CLI (0.177.4+) 会话巡检、进行中保护与安全回补脚本")
    p.add_argument("--codex-home", default=None, help="指定 CODEX_HOME 目录（默认读取环境变量或 ~/.codex）")
    p.add_argument("--min-user-turns", type=int, default=2, help="最低用户有效轮数（默认 2）")
    p.add_argument("--min-assistant-rounds", type=int, default=15, help="最低助手回复轮数（默认 15）")
    p.add_argument(
        "--active-grace-sec",
        type=int,
        default=300,
        help="进行中会话的静默保护秒数（默认 300s，防 ultra 深度思考被误判为中断）",
    )

    sub = p.add_subparsers(dest="command", required=True)

    ps = sub.add_parser("scan", help="扫描最近 N 小时的全部旧会话")
    ps.add_argument("--hours", type=float, default=24.0, help="回溯小时数（默认 24，0 表示全部）")
    ps.add_argument("--only-unqualified", action="store_true", help="仅显示未达标、进行中或被掐断的会话")
    ps.add_argument("--skip-running", action="store_true", help="跳过正在运行中的会话，仅列出可处理的静默旧会话")
    ps.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ps.set_defaults(func=cmd_scan)

    pc = sub.add_parser("check", help="检查单个 thread_id 是否已达标/运行中")
    pc.add_argument("thread_id", help="目标 Codex 会话的 thread_id")
    pc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pc.set_defaults(func=cmd_check)

    pr = sub.add_parser("resume", help="强校验 thread_id 存在且非运行中后原地续跑（杜绝误新开与并发撞流）")
    pr.add_argument("thread_id", help="必须存在的旧会话 thread_id")
    pr.add_argument("--prompt", required=True, help="续跑的真实工程/测试/验收提示词")
    pr.add_argument("--cwd", default=None, help="工作目录（默认自动沿用原会话 cwd）")
    pr.add_argument("--codex-bin", default=None, help="codex 可执行文件路径（默认从 PATH 查找）")
    pr.add_argument("--timeout", type=int, default=1800, help="单次执行总超时秒数（默认 1800s，防中途掐断）")
    pr.add_argument("--no-full-access", action="store_true", help="不附加 --dangerously-bypass-approvals-and-sandbox")
    pr.set_defaults(func=cmd_resume)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
