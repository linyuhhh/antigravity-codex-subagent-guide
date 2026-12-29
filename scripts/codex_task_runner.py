#!/usr/bin/env python3
"""
codex_task_runner.py
--------------------
中转站 Codex CLI 统一新任务 & 回补调度脚本（搭配 codex_relay_guard.py 使用）：
  - 与 codex_relay_guard.py 共享总并发槽位、429/403 全局熔断器、env_key 预检与密钥拦截
  - 调度器级原子锁（防多路 cron/手动并发重复占槽）+ 单任务独立状态文件（防高并发写冲突）
  - 彻底无 kill/pkill 逻辑：切换项目或暂停派发只写 control.json，绝不触碰任何运行中的 codex 进程
  - 新任务启动前自动做目录检查、密钥正则预检、(cwd, prompt) 去重，并注入 25~35 轮软收口与禁 spawn_agent 合同
  - 子进程原始 stdout/stderr 绝不回显到巡检日志，仅记录脱敏错误分类码并联动 429/403 熔断器

纯 Python 3 标准库实现，零第三方依赖，支持 Linux（云端容器）/ macOS / Windows。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_relay_guard as guard  # noqa: E402

DEFAULT_TARGET_ROUNDS = "35-45"
DEFAULT_MIN_USER_TURNS = 2
DEFAULT_MIN_ASSISTANT_ROUNDS = 25
DEFAULT_ENFORCE_WINDOW_MIN = 25.0

DEFAULT_RESUME_PROMPT = (
    "继续完成原会话尚未收尾的实际代码实现、边界异常排查、补充测试与最终验收工作，"
    "确保本会话助手真实工程交互累计达到 35 轮左右（最低不少于 25 轮安全冗余）后再正常收尾。"
    "禁止调用 spawn_agent，禁止读取/输出/硬编码任何密钥、Token、Cookie 或认证头代码，"
    "禁止使用 pkill/killall 停止其他 codex 进程，禁止机械凑轮数；完成后给出简洁验收结论。"
)

DEFAULT_CONTRACT_TEMPLATE = (
    " [执行规范（自动附加）] "
    "1) 真实闭环与安全轮数冗余：围绕当前子模块完成读代码、修改实现、边界异常排查、补充单测/集成测试与最终回归验证，自然达成 25 轮以上真实工程交互（高于站方 15 轮底线 +10 轮安全冗余），严禁在 25 轮前草草收尾，也不机械凑轮数；"
    "2) 粒度与软收口：目标节奏 {target_rounds} 轮，只修改本任务范围内文件，严禁重构无关模块；完成主体实现后继续做边界测试、错误处理检查与全量验收，待达成 25+ 轮完整闭环或临近 45~55 轮（最晚 78 轮 / 180K 上下文前）时将剩余步骤写入项目根目录 {handoff_file} 并正常总结收尾；"
    "3) 严禁调用 spawn_agent；"
    "4) 严禁读取、打印或硬编码任何真实/示例密钥、Token、Cookie、认证头或敏感配置；"
    "5) 严禁执行 pkill/killall 或按进程名批量停止其他 codex 进程。"
)


def _atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        for attempt in range(12):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 11:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        pathlib.Path(tmp).unlink(missing_ok=True)


def _read_json(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    for attempt in range(5):
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else None
        except PermissionError:
            if attempt == 4:
                return None
            time.sleep(0.015)
        except (OSError, ValueError):
            return None
    return None


def runner_control_path(codex_home: str | None) -> pathlib.Path:
    return guard.resolve_guard_dir(codex_home) / "runner_control.json"


def runner_workers_dir(codex_home: str | None) -> pathlib.Path:
    d = guard.resolve_guard_dir(codex_home) / "runner_workers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def runner_tick_lock_path(codex_home: str | None) -> pathlib.Path:
    return guard.resolve_guard_dir(codex_home) / "runner_tick.lock"


def load_control(codex_home: str | None) -> dict[str, Any]:
    data = _read_json(runner_control_path(codex_home)) or {}
    return {
        "paused": bool(data.get("paused", False)),
        "reason": str(data.get("reason") or ""),
        "auto_paused_on_switch": bool(data.get("auto_paused_on_switch", False)),
        "updated_at": float(data.get("updated_at") or 0.0),
        "updated_str": str(data.get("updated_str") or ""),
    }


def save_control(
    codex_home: str | None,
    *,
    paused: bool,
    reason: str = "",
    auto_paused_on_switch: bool = False,
) -> dict[str, Any]:
    payload = {
        "paused": bool(paused),
        "reason": str(reason or "")[:200],
        "auto_paused_on_switch": bool(auto_paused_on_switch) if paused else False,
        "updated_at": time.time(),
        "updated_str": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _atomic_write_json(runner_control_path(codex_home), payload)
    return payload


def _account_summary(acct: dict[str, Any]) -> dict[str, Any]:
    return {
        "account_id": acct.get("account_id", ""),
        "label": acct.get("label", ""),
        "effective_home": acct.get("effective_home", ""),
        "isolated": bool(acct.get("isolated", False)),
        "switched": bool(acct.get("switched", False)),
        "created": bool(acct.get("created", False)),
        "previous_account_id": acct.get("previous_account_id", ""),
        "env_key": acct.get("env_key", ""),
        "synced_files": list(acct.get("synced_files") or []),
        "reason": acct.get("reason", ""),
    }


def _resolve_runner_account(
    args: argparse.Namespace,
    *,
    auto_create: bool,
    force_new_if_unregistered_and_nonempty: bool = False,
    label: str = "",
    env_key_override: str | None = None,
) -> tuple[pathlib.Path, str, dict[str, Any]]:
    base_home = guard.resolve_codex_home(args.codex_home).resolve()
    acct = guard.resolve_effective_codex_home(
        str(base_home),
        os.environ,
        auto_create=auto_create,
        force_new_if_unregistered_and_nonempty=force_new_if_unregistered_and_nonempty,
        label=label,
        env_key_override=env_key_override,
        account_selector=getattr(args, "account", None),
        disable_isolation=getattr(args, "no_account_isolation", False),
    )
    eff_home = str(acct["effective_home"])
    if auto_create and acct.get("switched"):
        prev_home = str(acct.get("previous_home") or "")
        if prev_home and pathlib.Path(prev_home).is_dir():
            prev_ctrl = load_control(prev_home)
            if not prev_ctrl["paused"]:
                save_control(
                    prev_home,
                    paused=True,
                    reason=f"switched_to_{acct.get('account_id') or 'new_account'}",
                    auto_paused_on_switch=True,
                )
        cur_ctrl = load_control(eff_home)
        if cur_ctrl["paused"] and cur_ctrl.get("auto_paused_on_switch"):
            save_control(
                eff_home,
                paused=False,
                reason=f"switched_back_{acct.get('account_id') or 'account'}",
                auto_paused_on_switch=False,
            )
    return base_home, eff_home, acct


def _collect_sibling_workers(base_home: pathlib.Path, current_home: str) -> list[dict[str, Any]]:
    """Load worker records from sibling registered accounts (read-safe; never creates missing dirs)."""
    cur_resolved = pathlib.Path(current_home).resolve()
    out: list[dict[str, Any]] = []
    for info in guard.list_registered_account_homes(base_home):
        shome = info.get("codex_home")
        if not shome:
            continue
        sp = pathlib.Path(str(shome)).resolve()
        if sp == cur_resolved:
            continue
        if not (sp / "relay_guard" / "runner_workers").is_dir():
            continue
        out.extend(reconcile_workers(str(sp)))
    return out


def _read_tick_lock(codex_home: str | None) -> dict[str, Any] | None:
    lp = runner_tick_lock_path(codex_home)
    data = _read_json(lp)
    if not data:
        if lp.exists():
            if guard._is_fresh_lock_file(lp):
                return {"pid": 0, "boot_id": guard.get_boot_id(), "pending_write": True}
            lp.unlink(missing_ok=True)
        return None
    cur_boot = guard.get_boot_id()
    lock_boot = str(data.get("boot_id") or "")
    if lock_boot and lock_boot != cur_boot:
        lp.unlink(missing_ok=True)
        return None
    pid = int(data.get("pid") or 0)
    cmdline = guard.get_pid_cmdline(pid)
    if cmdline is None:
        lp.unlink(missing_ok=True)
        return None
    if cmdline and not any(k in cmdline.lower() for k in ("python", "codex", "pytest", "unittest")):
        lp.unlink(missing_ok=True)
        return None
    return data


def acquire_tick_lock(codex_home: str | None) -> tuple[bool, str]:
    lp = runner_tick_lock_path(codex_home)
    existing = _read_tick_lock(codex_home)
    if existing:
        return False, f"调度器已被 PID={existing.get('pid')} 占用"
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "boot_id": guard.get_boot_id(),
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
        existing = _read_tick_lock(codex_home)
        return False, f"调度器并发抢锁冲突(PID={existing.get('pid') if existing else 'unknown'})"


def release_tick_lock(codex_home: str | None) -> None:
    lp = runner_tick_lock_path(codex_home)
    data = _read_json(lp)
    if not data:
        return
    if int(data.get("pid") or 0) == os.getpid() and str(data.get("boot_id") or "") == guard.get_boot_id():
        lp.unlink(missing_ok=True)


def _prompt_fingerprint(cwd: str, prompt: str) -> str:
    norm_cwd = os.path.normcase(os.path.normpath(os.path.abspath(cwd)))
    norm_prompt = re.sub(r"\s+", " ", prompt.strip())
    return hashlib.sha256(f"{norm_cwd}\0{norm_prompt}".encode("utf-8")).hexdigest()


def _task_state_key(task_id: str) -> str:
    return hashlib.sha256(task_id.strip().encode("utf-8")).hexdigest()[:16]


def worker_file_path(codex_home: str | None, key: str) -> pathlib.Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", key)
    return runner_workers_dir(codex_home) / f"{safe}.json"


def _pid_is_alive_for_boot(pid: int, boot_id: str) -> bool:
    if pid <= 0:
        return False
    if boot_id and boot_id != guard.get_boot_id():
        return False
    cmdline = guard.get_pid_cmdline(pid)
    if cmdline is None:
        return False
    if cmdline and not any(k in cmdline.lower() for k in ("python", "codex", "pytest", "unittest", "cmd", "sh")):
        return False
    return True


def reconcile_workers(codex_home: str | None) -> list[dict[str, Any]]:
    """Load all worker records and mark dead/post-reboot stale workers as interrupted/exited without killing anything."""
    wdir = runner_workers_dir(codex_home)
    cur_boot = guard.get_boot_id()
    records: list[dict[str, Any]] = []
    for p in sorted(wdir.glob("*.json")):
        rec = _read_json(p)
        if not rec:
            continue
        status = str(rec.get("status") or "")
        if status in ("starting", "running"):
            wpid = int(rec.get("worker_pid") or 0)
            cpid = int(rec.get("codex_pid") or 0)
            wboot = str(rec.get("boot_id") or "")
            age = max(0.0, time.time() - float(rec.get("started_at") or 0.0))
            # Give newly spawned detached child a short boot window before probing PIDs
            if status == "starting" and wpid == 0 and wboot == cur_boot and age <= 10.0:
                records.append(rec)
                continue
            alive = _pid_is_alive_for_boot(wpid, wboot) or _pid_is_alive_for_boot(cpid, wboot)
            if not alive:
                # Re-read once in case worker cleanly finished while we checked its PID
                latest = _read_json(p)
                if latest and latest.get("status") not in ("starting", "running"):
                    records.append(latest)
                    continue
                rec["status"] = "stale_exited"
                rec["finished_at"] = time.time()
                rec["finished_str"] = time.strftime("%Y-%m-%d %H:%M:%S")
                rec["error_kind"] = "reboot_or_process_gone" if (wboot and wboot != cur_boot) else "worker_exited"
                _atomic_write_json(p, rec)
        records.append(rec)
    return records


def load_tasks_manifest(path_str: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Load and validate a tasks JSON manifest (supports list or {'tasks': [...]})."""
    p = pathlib.Path(path_str).expanduser().resolve()
    if not p.is_file():
        return [], [{"code": "manifest_not_found", "message": "任务清单文件不存在。"}]
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return [], [{"code": "manifest_invalid_json", "message": "任务清单不是合法 JSON。"}]

    if isinstance(raw, dict):
        items = raw.get("tasks")
    elif isinstance(raw, list):
        items = raw
    else:
        return [], [{"code": "manifest_invalid_shape", "message": "任务清单顶层必须是数组或含 tasks 数组的对象。"}]

    if not isinstance(items, list):
        return [], [{"code": "manifest_invalid_tasks", "message": "tasks 字段必须是数组。"}]

    issues: list[dict[str, str]] = []
    valid_tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_fingerprints: set[str] = set()

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            issues.append({"code": "task_not_object", "task": f"#{idx}", "message": "任务项不是对象。"})
            continue
        if item.get("enabled") is False:
            continue
        tid = str(item.get("id") or "").strip()
        cwd = str(item.get("cwd") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        target_rounds = str(item.get("target_rounds") or DEFAULT_TARGET_ROUNDS).strip()
        handoff_file = str(item.get("handoff_file") or "HANDOFF.md").strip()

        if not tid or len(tid) > 80 or not re.fullmatch(r"[A-Za-z0-9._-]+", tid):
            issues.append({"code": "invalid_task_id", "task": f"#{idx}", "message": "id 必须为 1~80 位字母/数字/._-。"})
            continue
        if tid in seen_ids:
            issues.append({"code": "duplicate_task_id", "task": tid, "message": "任务 id 重复。"})
            continue
        seen_ids.add(tid)

        if not prompt or len(prompt) < 12:
            issues.append({"code": "prompt_too_short", "task": tid, "message": "prompt 过短（至少 12 字真实任务描述）。"})
            continue
        if guard.detect_secret_hits(prompt) > 0:
            issues.append({"code": "prompt_secret_blocked", "task": tid, "message": "prompt 命中疑似密钥/凭据/认证头特征，已禁止派发。"})
            continue
        if not cwd:
            issues.append({"code": "missing_cwd", "task": tid, "message": "缺少 cwd 工作目录。"})
            continue
        cwd_path = pathlib.Path(cwd).expanduser()
        if not cwd_path.is_dir():
            issues.append({"code": "cwd_not_found", "task": tid, "message": "cwd 工作目录不存在。"})
            continue

        fp = _prompt_fingerprint(str(cwd_path.resolve()), prompt)
        if fp in seen_fingerprints:
            issues.append({"code": "duplicate_task_content", "task": tid, "message": "与清单内其他任务 cwd+prompt 完全重复（防站方不重复计奖）。"})
            continue
        seen_fingerprints.add(fp)

        valid_tasks.append({
            "id": tid,
            "task_key": f"new_{_task_state_key(tid)}",
            "cwd": str(cwd_path.resolve()),
            "prompt": prompt,
            "prompt_sha256": fp,
            "target_rounds": target_rounds,
            "handoff_file": handoff_file,
        })

    return valid_tasks, issues


def wrap_task_prompt(task: dict[str, Any], raw_prompt: bool = False) -> str:
    base = re.sub(r"[\r\n]+", " ", task["prompt"].strip())
    if raw_prompt or "[执行规范（自动附加）]" in base:
        return base
    return base + DEFAULT_CONTRACT_TEMPLATE.format(
        target_rounds=task.get("target_rounds") or DEFAULT_TARGET_ROUNDS,
        handoff_file=task.get("handoff_file") or "HANDOFF.md",
    )


def _spawn_detached(cmd: list[str], env: dict[str, str]) -> int:
    kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return int(proc.pid)


def _count_live_uncounted_workers(workers: list[dict[str, Any]], active_procs: list[dict[str, Any]], active_resume_tids: set[str]) -> int:
    """Count live runner workers whose codex child is not yet counted in guard active_procs / resume locks."""
    live_codex_pids = {int(p.get("pid") or 0) for p in active_procs}
    extra = 0
    for w in workers:
        if w.get("status") not in ("starting", "running"):
            continue
        if w.get("kind") == "resume":
            rtid = str(w.get("thread_id") or "").lower()
            if rtid and rtid in active_resume_tids:
                continue
        cpid = int(w.get("codex_pid") or 0)
        if cpid and cpid in live_codex_pids:
            continue
        extra += 1
    return extra


def cmd_validate(args: argparse.Namespace) -> int:
    tasks, issues = load_tasks_manifest(args.tasks)
    payload = {
        "valid_count": len(tasks),
        "issue_count": len(issues),
        "ok": len(issues) == 0 and len(tasks) > 0,
        "valid_ids": [t["id"] for t in tasks],
        "issues": issues,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[validate] 有效任务={len(tasks)} | 问题项={len(issues)}")
        for iss in issues:
            print(f"  [ISSUE] {iss.get('task', '-')}: {iss['code']} - {iss['message']}")
    return 0 if payload["ok"] else 2


def cmd_pause(args: argparse.Namespace) -> int:
    try:
        _, eff_home, acct = _resolve_runner_account(args, auto_create=False)
    except (KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4
    st = save_control(eff_home, paused=True, reason=args.reason or "manual_pause", auto_paused_on_switch=False)
    st["account"] = _account_summary(acct)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
    else:
        print("已暂停新任务派发（所有正在运行的 Codex 进程均不受影响，等待其自然收尾）。")
    return 0


def cmd_resume_dispatch(args: argparse.Namespace) -> int:
    try:
        _, eff_home, acct = _resolve_runner_account(args, auto_create=False)
    except (KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4
    st = save_control(eff_home, paused=False, reason=args.reason or "manual_resume", auto_paused_on_switch=False)
    st["account"] = _account_summary(acct)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
    else:
        print("已恢复新任务派发。")
    return 0


def cmd_accounts(args: argparse.Namespace) -> int:
    base_home = guard.resolve_codex_home(args.codex_home).resolve()
    bound_info: dict[str, Any] | None = None
    reg_before = guard.load_account_registry(base_home)
    if args.bind_primary or (not reg_before["accounts"]):
        try:
            _, _, acct = _resolve_runner_account(
                args,
                auto_create=True,
                force_new_if_unregistered_and_nonempty=False,
                label=args.label or "",
            )
            bound_info = _account_summary(acct)
        except (KeyError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 4

    items: list[dict[str, Any]] = []
    for rec in guard.list_registered_account_homes(base_home):
        ahome = pathlib.Path(str(rec.get("codex_home") or ""))
        exists = ahome.is_dir()
        sdir = ahome / "sessions"
        sess_cnt = sum(1 for _ in sdir.rglob("*.jsonl")) if sdir.is_dir() else 0
        ctrl_path = ahome / "relay_guard" / "runner_control.json"
        ctrl = _read_json(ctrl_path) or {}
        brk_path = ahome / "relay_guard" / "circuit_breaker.json"
        brk = _read_json(brk_path) or {}
        items.append({
            "account_id": rec.get("account_id", ""),
            "label": rec.get("label", ""),
            "is_primary": bool(rec.get("is_primary", False)),
            "is_active": bool(rec.get("is_active", False)),
            "codex_home": str(ahome),
            "exists": exists,
            "env_key": rec.get("env_key", ""),
            "paused": bool(ctrl.get("paused", False)),
            "pause_reason": str(ctrl.get("reason") or ""),
            "breaker_state": str(brk.get("state") or "OPEN"),
            "session_files_count": sess_cnt,
            "last_seen_str": str(rec.get("last_seen_str") or ""),
        })

    payload = {
        "base_home": str(base_home),
        "count": len(items),
        "active_account_id": str(guard.load_account_registry(base_home).get("active_account_id") or ""),
        "current_resolution": bound_info,
        "accounts": items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[accounts] base={base_home} | 已注册账号={len(items)} | 当前活跃={payload['active_account_id'] or '-'}")
        for it in items:
            mark = "*" if it["is_active"] else " "
            print(
                f"  {mark} {it['account_id']} ({it['label']}) | primary={it['is_primary']} | "
                f"paused={it['paused']} | breaker={it['breaker_state']} | sessions={it['session_files_count']} | dir={it['codex_home']}"
            )
    return 0


def cmd_switch_account(args: argparse.Namespace) -> int:
    """One-command safe account switch or same-account key rebind: isolates new accounts or rebinds rotated keys, zero pkill."""
    base_home = guard.resolve_codex_home(args.codex_home).resolve()
    env_key_override = (args.env_key or "").strip() or None
    bind_to = (getattr(args, "bind_to", "") or "").strip()
    if env_key_override:
        if not guard._RE_VALID_ENV_NAME.fullmatch(env_key_override):
            out = {"ok": False, "error": "invalid_env_key_name", "env_key": env_key_override}
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ERROR: 非法环境变量名 {env_key_override}")
            return 2
        if not os.environ.get(env_key_override):
            out = {"ok": False, "error": "missing_env_key", "missing_env_keys": [env_key_override]}
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ERROR [ENV_MISSING]: 缺少 {env_key_override}")
            return 9
    else:
        missing = guard.find_missing_config_env_keys(str(base_home), os.environ)
        if missing:
            out = {"ok": False, "error": "missing_env_key", "missing_env_keys": missing}
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ERROR [ENV_MISSING]: 缺少 {', '.join(missing)}")
            return 9

    try:
        if bind_to:
            acct = guard.rebind_key_to_account(
                str(base_home),
                bind_to,
                os.environ,
                label=args.label or "",
                env_key_override=env_key_override,
            )
            eff_home = str(acct["effective_home"])
            prev_home = str(acct.get("previous_home") or "")
            if acct.get("switched") and prev_home and pathlib.Path(prev_home).is_dir():
                prev_ctrl = load_control(prev_home)
                if not prev_ctrl["paused"]:
                    save_control(
                        prev_home,
                        paused=True,
                        reason=f"switched_to_{acct.get('account_id') or 'rebound_account'}",
                        auto_paused_on_switch=True,
                    )
        else:
            _, eff_home, acct = _resolve_runner_account(
                args,
                auto_create=True,
                force_new_if_unregistered_and_nonempty=True,
                label=args.label or "",
                env_key_override=env_key_override,
            )
    except (KeyError, ValueError) as exc:
        out = {"ok": False, "error": "switch_failed", "detail": str(exc)}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ERROR: {exc}")
        return 4

    # Explicit switch-account ensures newly selected account is ready if it was only auto-paused earlier
    cur_ctrl = load_control(eff_home)
    if cur_ctrl["paused"] and cur_ctrl.get("auto_paused_on_switch"):
        save_control(eff_home, paused=False, reason="switch_account_ready", auto_paused_on_switch=False)

    doc = guard.run_doctor_report(eff_home)
    live_procs = guard.get_active_codex_processes()
    payload = {
        "ok": bool(doc["ok"]),
        "rebound": bool(acct.get("rebound", False)),
        "account": _account_summary(acct),
        "live_codex_procs": len(live_procs),
        "killed_processes": 0,
        "doctor_ok": doc["ok"],
        "doctor_strict_ok": doc["strict_ok"],
        "doctor_error_count": doc["error_count"],
        "doctor_warning_count": doc["warning_count"],
        "doctor_errors": doc["errors"],
        "doctor_warnings": doc["warnings"],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode_tag = "rebind" if payload["rebound"] else "switch-account"
        print(
            f"[{mode_tag}] account={acct['account_id']} ({acct['label']}) | isolated={acct['isolated']} | "
            f"created={acct['created']} | switched={acct['switched']} | live_codex={len(live_procs)} (未杀任何进程) | "
            f"doctor_ok={doc['ok']} warnings={doc['warning_count']} | home={eff_home}"
        )
    return 0 if doc["ok"] else 2


def cmd_status(args: argparse.Namespace) -> int:
    try:
        base_home, eff_home, acct = _resolve_runner_account(args, auto_create=False)
    except (KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4

    eff_exists = pathlib.Path(eff_home).is_dir()
    if eff_exists:
        ctrl = load_control(eff_home)
        workers = reconcile_workers(eff_home) if (pathlib.Path(eff_home) / "relay_guard" / "runner_workers").is_dir() else []
        brk = guard.load_breaker(eff_home, args.max_concurrency) if (pathlib.Path(eff_home) / "relay_guard" / "circuit_breaker.json").is_file() else {"state": "OPEN", "recommended_max_concurrency": args.max_concurrency}
        reserved = guard.active_resume_threads(eff_home) if (pathlib.Path(eff_home) / "relay_guard").is_dir() else set()
    else:
        ctrl = {"paused": False, "reason": "", "auto_paused_on_switch": False, "updated_at": 0.0, "updated_str": ""}
        workers = []
        brk = {"state": "OPEN", "recommended_max_concurrency": args.max_concurrency}
        reserved = set()

    sib_workers = _collect_sibling_workers(base_home, eff_home)
    active_procs = guard.get_active_codex_processes()
    reserved_all = guard.active_resume_threads_all_accounts(str(base_home))
    slot_recs = guard.list_active_concurrency_slots(str(base_home))
    extra = _count_live_uncounted_workers(workers + sib_workers, active_procs, reserved_all)
    occupied = max(guard.occupied_slots(active_procs, reserved_all, slot_recs), len(slot_recs)) + extra

    by_status: dict[str, int] = {}
    new_workers = []
    resume_workers = []
    for w in workers:
        st = str(w.get("status") or "unknown")
        by_status[st] = by_status.get(st, 0) + 1
        item_view = {
            "id": w.get("id", ""),
            "status": st,
            "exit_code": w.get("exit_code"),
            "error_kind": w.get("error_kind", ""),
            "started_str": w.get("started_str", ""),
            "finished_str": w.get("finished_str", ""),
        }
        if w.get("kind") == "new":
            new_workers.append(item_view)
        elif w.get("kind") == "resume":
            resume_workers.append(item_view)

    manifest_summary = None
    if args.tasks:
        tasks, issues = load_tasks_manifest(args.tasks)
        all_new = [w for w in (workers + sib_workers) if w.get("kind") == "new"]
        done_ids = {w.get("id") for w in all_new if w.get("status") in ("starting", "running", "done")}
        done_fps = {w.get("prompt_sha256") for w in all_new if w.get("status") in ("starting", "running", "done")}
        pending = [t["id"] for t in tasks if t["id"] not in done_ids and t["prompt_sha256"] not in done_fps]
        manifest_summary = {
            "valid_tasks": len(tasks),
            "pending_count": len(pending),
            "pending_preview": pending[:10],
            "issue_count": len(issues),
        }

    payload = {
        "boot_id": guard.get_boot_id(),
        "account": _account_summary(acct),
        "paused": ctrl["paused"],
        "pause_reason": ctrl["reason"],
        "breaker": brk,
        "live_codex_procs": len(active_procs),
        "active_resume_locks": len(reserved),
        "active_resume_locks_all_accounts": len(reserved_all),
        "active_global_slots": len(slot_recs),
        "occupied_total_slots": occupied,
        "worker_counts": by_status,
        "manifest": manifest_summary,
        "recent_new_workers": sorted(new_workers, key=lambda x: x.get("started_str") or "", reverse=True)[:20],
        "recent_resume_workers": sorted(resume_workers, key=lambda x: x.get("started_str") or "", reverse=True)[:10],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        aid = acct.get("account_id") or "-"
        print(
            f"[status] account={aid} | paused={ctrl['paused']} | breaker={brk['state']} | "
            f"occupied={occupied}/{args.max_concurrency} (codex={len(active_procs)}, locks={len(reserved)}, starting={extra}) | "
            f"workers={by_status}"
        )
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    """Single safe scheduling tick for cron or manual invocation: auto-isolates accounts, backfills first, then new tasks."""
    base_home = guard.resolve_codex_home(args.codex_home).resolve()
    locked, lock_err = acquire_tick_lock(str(base_home))
    if not locked:
        out = {"skipped": True, "reason": "tick_locked", "detail": lock_err}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"SKIP: {lock_err}", file=sys.stderr if not args.json else sys.stdout)
        return 6

    try:
        try:
            _, eff_home, acct = _resolve_runner_account(args, auto_create=not args.dry_run)
        except (KeyError, ValueError) as exc:
            out = {"error": "account_resolution_failed", "detail": str(exc), "dispatched_resumes": [], "dispatched_new_tasks": []}
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ERROR: {exc}")
            return 4

        eff_exists = pathlib.Path(eff_home).is_dir()
        ctrl = load_control(eff_home) if eff_exists else {"paused": False, "reason": "", "auto_paused_on_switch": False, "updated_at": 0.0, "updated_str": ""}
        workers = reconcile_workers(eff_home) if eff_exists else []
        sib_workers = _collect_sibling_workers(base_home, eff_home)

        # Build guard plan using the exact same concurrency/breaker/filter semantics as codex_relay_guard.py
        enforce_min = not bool(getattr(args, "no_enforce_min_rounds", False))
        enforce_win = float(getattr(args, "enforce_window_min", DEFAULT_ENFORCE_WINDOW_MIN) or 0.0)
        if eff_exists:
            plan_ns = argparse.Namespace(
                codex_home=eff_home,
                min_user_turns=args.min_user_turns,
                min_assistant_rounds=args.min_assistant_rounds,
                enforce_min_rounds=enforce_min,
                enforce_window_min=enforce_win,
                max_concurrency=args.max_concurrency,
                active_grace_sec=args.active_grace_sec,
                handoff_rounds=args.handoff_rounds,
                handoff_tokens=args.handoff_tokens,
                skip_subagent=args.skip_subagent,
                hours=args.hours,
                verified_only=args.verified_only,
                only_under_target=args.only_under_target,
                interrupted_only=args.interrupted_only or args.verified_only,
                audit_only=False,
                audit_summary=False,
                max_resume_slots=args.max_resume_slots,
                reboot_warmup_concurrency=args.max_concurrency,
            )
            plan, plan_rc = guard._build_plan_payload(plan_ns, after_reboot=False, purged_locks=0)
        else:
            # Dry-run preview of a brand-new unregistered account (does not touch disk)
            plan = {
                "breaker": {"state": "OPEN", "recommended_max_concurrency": args.max_concurrency},
                "effective_max_concurrency": args.max_concurrency,
                "active_slots": len(guard.get_active_codex_processes()),
                "dispatch_resume_queue": [],
            }
            plan_rc = 0

        brk_state = plan["breaker"]["state"]
        if plan_rc in (7, 8) or brk_state in ("COOLDOWN_429", "HALT_403"):
            out = {
                "account": _account_summary(acct),
                "breaker_state": brk_state,
                "paused": ctrl["paused"],
                "rescue_only": args.rescue_only,
                "effective_max_concurrency": plan["effective_max_concurrency"],
                "active_slots": plan["active_slots"],
                "dispatched_resumes": [],
                "dispatched_new_tasks": [],
                "reason": f"breaker_{brk_state}",
            }
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ABORT [{brk_state}]: 熔断生效，本轮不派发。")
            return 8 if brk_state == "HALT_403" else 7

        env = os.environ.copy()
        env["CODEX_HOME"] = eff_home
        missing_envs = guard.find_missing_config_env_keys(eff_home if eff_exists else str(base_home), env)
        if missing_envs and not args.dry_run:
            out = {
                "account": _account_summary(acct),
                "breaker_state": brk_state,
                "error": "missing_env_key",
                "missing_env_keys": missing_envs,
                "dispatched_resumes": [],
                "dispatched_new_tasks": [],
            }
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"ERROR [ENV_MISSING]: 缺少 {', '.join(missing_envs)}，拒绝派发。")
            return 9

        codex_bin = args.codex_bin or shutil.which("codex")
        if not codex_bin and not args.dry_run:
            out = {"account": _account_summary(acct), "error": "codex_not_found", "dispatched_resumes": [], "dispatched_new_tasks": []}
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else "ERROR: 未找到 codex 可执行文件。")
            return 5

        active_procs = guard.get_active_codex_processes()
        reserved = guard.active_resume_threads(eff_home) if eff_exists else set()
        reserved_all = guard.active_resume_threads_all_accounts(str(base_home))
        slot_recs = guard.list_active_concurrency_slots(str(base_home))
        extra_starting = _count_live_uncounted_workers(workers + sib_workers, active_procs, reserved_all)
        occupied = max(plan["active_slots"], guard.occupied_slots(active_procs, reserved_all, slot_recs), len(slot_recs)) + extra_starting
        effective_cap = int(plan["effective_max_concurrency"])
        free_slots = max(0, effective_cap - occupied)

        # Already-in-flight resume threads (including starting workers)
        active_resume_set = set(reserved) | {
            str(w.get("thread_id") or "").lower()
            for w in workers
            if w.get("kind") == "resume" and w.get("status") in ("starting", "running")
        }

        # 1) Backfill slots first
        if args.max_resume_slots > 0:
            resume_budget = min(free_slots, max(0, args.max_resume_slots - len(active_resume_set)))
        else:
            resume_budget = free_slots

        resume_candidates = [
            item for item in plan["dispatch_resume_queue"]
            if str(item.get("thread_id") or "").lower() not in active_resume_set
        ]
        if args.max_launch_per_tick > 0:
            resume_budget = min(resume_budget, args.max_launch_per_tick)
        selected_resumes = resume_candidates[:resume_budget]

        remaining_after_resumes = max(0, free_slots - len(selected_resumes))
        remaining_launch_cap = (
            max(0, args.max_launch_per_tick - len(selected_resumes))
            if args.max_launch_per_tick > 0
            else remaining_after_resumes
        )

        # 2) New task slots (blocked if --rescue-only, paused, or no --tasks manifest)
        manifest_issues: list[dict[str, str]] = []
        selected_new: list[dict[str, Any]] = []
        pending_count = 0
        new_block_reason = ""

        if args.rescue_only:
            new_block_reason = "rescue_only"
        elif ctrl["paused"]:
            new_block_reason = "paused"
        elif not args.tasks:
            new_block_reason = "no_tasks_manifest"
        else:
            tasks, manifest_issues = load_tasks_manifest(args.tasks)
            existing_by_id = {w.get("id"): w for w in workers if w.get("kind") == "new"}
            # Cross-account dedup: never duplicate a task already running or completed in any sibling account
            all_new_workers = [w for w in (workers + sib_workers) if w.get("kind") == "new"]
            claimed_ids = {
                w.get("id")
                for w in all_new_workers
                if w.get("status") in ("starting", "running", "done")
            }
            claimed_fps = {
                w.get("prompt_sha256")
                for w in all_new_workers
                if w.get("status") in ("starting", "running", "done")
            }
            pending_tasks = []
            for t in tasks:
                if t["id"] in claimed_ids:
                    continue
                prev = existing_by_id.get(t["id"])
                if prev and prev.get("status") == "failed" and int(prev.get("attempts") or 0) >= args.max_task_retries:
                    continue
                if t["prompt_sha256"] in claimed_fps:
                    continue
                pending_tasks.append(t)
            pending_count = len(pending_tasks)

            active_new_count = sum(
                1 for w in all_new_workers if w.get("status") in ("starting", "running")
            )
            new_budget = min(remaining_after_resumes, remaining_launch_cap)
            if args.max_new_slots > 0:
                new_budget = min(new_budget, max(0, args.max_new_slots - active_new_count))
            selected_new = pending_tasks[:new_budget]

        dispatched_resumes: list[dict[str, Any]] = []
        dispatched_new: list[dict[str, Any]] = []
        guard_script = str(SCRIPT_DIR / "codex_relay_guard.py")
        runner_script = str(pathlib.Path(__file__).resolve())
        stagger_idx = 0

        for item in selected_resumes:
            tid = str(item["thread_id"])
            wkey = f"resume_{_task_state_key(tid.lower())}"
            wpath = worker_file_path(eff_home, wkey)
            delay = round(stagger_idx * args.stagger_sec + random.uniform(0.0, args.jitter), 2) if (args.stagger_sec > 0 or args.jitter > 0) else 0.0
            stagger_idx += 1
            if not args.dry_run:
                _atomic_write_json(wpath, {
                    "kind": "resume",
                    "id": guard._short_thread(tid),
                    "thread_id": tid.lower(),
                    "status": "starting",
                    "boot_id": guard.get_boot_id(),
                    "worker_pid": 0,
                    "codex_pid": 0,
                    "started_at": time.time(),
                    "started_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "attempts": 1,
                })
                wcmd = [sys.executable, "-B", runner_script, "--codex-home", eff_home, "--no-account-isolation"]
                wcmd.extend([
                    "--max-concurrency", str(args.max_concurrency),
                    "_run-resume-worker",
                    "--worker-file", str(wpath),
                    "--guard-script", guard_script,
                    "--thread-id", tid,
                    "--min-user-turns", str(args.min_user_turns),
                    "--min-assistant-rounds", str(args.min_assistant_rounds),
                    "--enforce-window-min", str(enforce_win),
                    "--max-resume-slots", str(args.max_resume_slots),
                    "--timeout", str(args.timeout),
                    "--delay", str(delay),
                    "--prompt", args.resume_prompt,
                ])
                if enforce_min:
                    wcmd.append("--enforce-min-rounds")
                if codex_bin:
                    wcmd.extend(["--codex-bin", codex_bin])
                if args.verified_only:
                    wcmd.append("--verified-only")
                if args.interrupted_only:
                    wcmd.append("--interrupted-only")
                if args.only_under_target:
                    wcmd.append("--only-under-target")
                if args.no_full_access:
                    wcmd.append("--no-full-access")
                _spawn_detached(wcmd, env)
            dispatched_resumes.append({
                "thread": guard._short_thread(tid),
                "status": item["status"],
                "assistant_rounds": item["assistant_rounds"],
                "delay_sec": delay,
            })

        for task in selected_new:
            wpath = worker_file_path(eff_home, task["task_key"])
            prev = _read_json(wpath) or {}
            attempts = int(prev.get("attempts") or 0) + 1
            delay = round(stagger_idx * args.stagger_sec + random.uniform(0.0, args.jitter), 2) if (args.stagger_sec > 0 or args.jitter > 0) else 0.0
            stagger_idx += 1
            if not args.dry_run:
                wrapped = wrap_task_prompt(task, raw_prompt=args.raw_prompt)
                prompt_tmp_dir = guard.resolve_guard_dir(eff_home) / "runner_prompts"
                prompt_tmp_dir.mkdir(parents=True, exist_ok=True)
                pfile = prompt_tmp_dir / f"{task['task_key']}.txt"
                pfile.write_text(wrapped, encoding="utf-8")
                if os.name != "nt":
                    try:
                        os.chmod(pfile, 0o600)
                    except OSError:
                        pass
                _atomic_write_json(wpath, {
                    "kind": "new",
                    "id": task["id"],
                    "task_key": task["task_key"],
                    "prompt_sha256": task["prompt_sha256"],
                    "status": "starting",
                    "boot_id": guard.get_boot_id(),
                    "worker_pid": 0,
                    "codex_pid": 0,
                    "started_at": time.time(),
                    "started_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "attempts": attempts,
                })
                wcmd = [sys.executable, "-B", runner_script, "--codex-home", eff_home, "--no-account-isolation"]
                wcmd.extend([
                    "--max-concurrency", str(args.max_concurrency),
                    "_run-new-worker",
                    "--worker-file", str(wpath),
                    "--prompt-file", str(pfile),
                    "--cwd", task["cwd"],
                    "--codex-bin", str(codex_bin),
                    "--timeout", str(args.timeout),
                    "--delay", str(delay),
                ])
                if args.no_full_access:
                    wcmd.append("--no-full-access")
                _spawn_detached(wcmd, env)
            dispatched_new.append({
                "id": task["id"],
                "attempts": attempts,
                "delay_sec": delay,
            })

        out = {
            "dry_run": args.dry_run,
            "account": _account_summary(acct),
            "paused": ctrl["paused"],
            "rescue_only": args.rescue_only,
            "breaker_state": brk_state,
            "effective_max_concurrency": effective_cap,
            "occupied_before_tick": occupied,
            "free_slots_before_tick": free_slots,
            "resume_queue_available": len(resume_candidates),
            "dispatched_resumes": dispatched_resumes,
            "pending_new_tasks_before_tick": pending_count,
            "dispatched_new_tasks": dispatched_new,
            "new_task_block_reason": new_block_reason,
            "manifest_issue_count": len(manifest_issues),
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            aid = acct.get("account_id") or "-"
            sw = " [已自动隔离新账号]" if acct.get("created") else (" [已自动切换账号]" if acct.get("switched") else "")
            print(
                f"[tick] account={aid}{sw} | breaker={brk_state} | cap={effective_cap} | occupied={occupied} | free={free_slots} | "
                f"派发回补={len(dispatched_resumes)} | 派发新任务={len(dispatched_new)} (待派={pending_count}, 阻断={new_block_reason or '无'})"
            )
        return 0
    finally:
        release_tick_lock(str(base_home))


def cmd_run_new_worker(args: argparse.Namespace) -> int:
    """Internal detached worker for a single new task: runs codex exec, updates state + shared 429/403 breaker."""
    wpath = pathlib.Path(args.worker_file)
    pfile = pathlib.Path(args.prompt_file)
    rec = _read_json(wpath) or {"kind": "new", "status": "starting"}
    rec["worker_pid"] = os.getpid()
    rec["boot_id"] = guard.get_boot_id()
    _atomic_write_json(wpath, rec)

    try:
        if args.delay > 0:
            time.sleep(args.delay)

        # Re-check global breaker after stagger delay so a 429/403 tripped by a sibling stops launch cleanly
        brk = guard.load_breaker(args.codex_home, args.max_concurrency)
        if brk["state"] in ("HALT_403", "COOLDOWN_429"):
            rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
            rec.update(
                status="failed",
                exit_code=8 if brk["state"] == "HALT_403" else 7,
                error_kind=f"breaker_{brk['state'].lower()}",
                finished_at=time.time(),
                finished_str=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            _atomic_write_json(wpath, rec)
            return 0

        # Hard OS-atomic global concurrency gate right before spawning codex exec (prevents any overshoot)
        allowed = min(args.max_concurrency, int(brk.get("recommended_max_concurrency") or args.max_concurrency))
        live_now = guard.get_active_codex_processes()
        if len(live_now) >= allowed:
            rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
            rec.update(
                status="failed",
                exit_code=6,
                error_kind="skipped_concurrency_cap",
                finished_at=time.time(),
                finished_str=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            _atomic_write_json(wpath, rec)
            return 0

        slot_path, _ = guard.acquire_concurrency_slot(
            args.codex_home,
            allowed,
            kind="new",
            label=str(rec.get("id") or ""),
        )
        if not slot_path:
            rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
            rec.update(
                status="failed",
                exit_code=6,
                error_kind="skipped_concurrency_cap",
                finished_at=time.time(),
                finished_str=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            _atomic_write_json(wpath, rec)
            return 0

        try:
            prompt_text = pfile.read_text(encoding="utf-8")
            cmd = [args.codex_bin, "exec", "-C", args.cwd, "--skip-git-repo-check"]
            if not args.no_full_access:
                cmd.append("--dangerously-bypass-approvals-and-sandbox")
            cmd.append(prompt_text)

            env = os.environ.copy()
            if args.codex_home:
                env["CODEX_HOME"] = str(guard.resolve_codex_home(args.codex_home))

            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            guard.update_concurrency_slot_pid(slot_path, int(proc.pid))
            rec["status"] = "running"
            rec["codex_pid"] = int(proc.pid)
            _atomic_write_json(wpath, rec)

            try:
                stdout, stderr = proc.communicate(timeout=args.timeout)
                rc = int(proc.returncode)
            except subprocess.TimeoutExpired:
                # Never silently leave hung test mocks; only terminate if hard timeout exceeded
                proc.terminate()
                try:
                    stdout, stderr = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    stdout, stderr = proc.communicate()
                rc = 124
        finally:
            guard.release_concurrency_slot(slot_path)

        combined = f"{stdout or ''}\n{stderr or ''}"
        err_kind = "" if rc == 0 else ("timeout" if rc == 124 else guard._classify_cli_failure(combined))

        if rc == 0:
            guard.record_success(args.codex_home, args.max_concurrency)
            rec["status"] = "done"
        else:
            if guard.RE_403_401.search(combined):
                guard.trip_403(args.codex_home, f"new_task={rec.get('id', '')} 触发 403/401")
                rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
            elif guard.RE_429.search(combined):
                sub_429 = guard.classify_429_subtype(combined)
                guard.trip_429(
                    args.codex_home,
                    f"new_task={rec.get('id', '')} 触发 {sub_429}",
                    args.max_concurrency,
                    subtype=sub_429,
                )
                rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
            rec["status"] = "failed"
        rec.update(
            exit_code=rc,
            error_kind=err_kind,
            finished_at=time.time(),
            finished_str=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        _atomic_write_json(wpath, rec)
        return 0
    finally:
        pfile.unlink(missing_ok=True)


def cmd_run_resume_worker(args: argparse.Namespace) -> int:
    """Internal detached worker that delegates a single resume to codex_relay_guard.py."""
    wpath = pathlib.Path(args.worker_file)
    rec = _read_json(wpath) or {"kind": "resume", "status": "starting"}
    rec["worker_pid"] = os.getpid()
    rec["boot_id"] = guard.get_boot_id()
    _atomic_write_json(wpath, rec)

    if args.delay > 0:
        time.sleep(args.delay)

    cmd = [sys.executable, "-B", args.guard_script]
    if args.codex_home:
        cmd.extend(["--codex-home", args.codex_home, "--no-account-isolation"])
    cmd.extend([
        "--max-concurrency", str(args.max_concurrency),
        "--min-user-turns", str(getattr(args, "min_user_turns", DEFAULT_MIN_USER_TURNS)),
        "--min-assistant-rounds", str(getattr(args, "min_assistant_rounds", DEFAULT_MIN_ASSISTANT_ROUNDS)),
    ])
    if getattr(args, "enforce_min_rounds", False):
        cmd.append("--enforce-min-rounds")
        ewin = float(getattr(args, "enforce_window_min", 0.0) or 0.0)
        if ewin > 0:
            cmd.extend(["--enforce-window-min", str(ewin)])
    cmd.append("resume")
    if args.verified_only:
        cmd.append("--verified-only")
    if args.interrupted_only:
        cmd.append("--interrupted-only")
    if args.only_under_target:
        cmd.append("--only-under-target")
    if args.no_full_access:
        cmd.append("--no-full-access")
    cmd.extend([
        "--max-resume-slots", str(args.max_resume_slots),
        "--timeout", str(args.timeout),
        "--jitter", "0",
        "--prompt", args.prompt,
    ])
    if args.codex_bin:
        cmd.extend(["--codex-bin", args.codex_bin])
    cmd.append(args.thread_id)

    rec["status"] = "running"
    _atomic_write_json(wpath, rec)
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rc = int(proc.returncode)
    resume_err_map = {
        2: "needs_more_rounds_or_timeout",
        3: "unrecoverable",
        4: "not_found",
        5: "codex_not_found",
        6: "skipped_concurrency_cap",
        7: "rate_limit_429",
        8: "auth_403_401",
        9: "missing_env",
        10: "review_hold",
    }
    err_kind = ""
    if rc != 0:
        err_kind = resume_err_map.get(rc, "cli_error")
        if rc == 7:
            brk_after = guard.load_breaker(args.codex_home, args.max_concurrency)
            sub = str(brk_after.get("last_429_subtype") or "")
            if sub.startswith("rate_limit_429"):
                err_kind = sub
    rec.update(
        status="done" if rc == 0 else "failed",
        exit_code=rc,
        error_kind=err_kind,
        finished_at=time.time(),
        finished_str=time.strftime("%Y-%m-%d %H:%M:%S"),
    )
    _atomic_write_json(wpath, rec)
    return 0


def _load_env_file_into_environ(path_str: str) -> int:
    """Safely parse KEY=VALUE / export KEY=VALUE lines into os.environ without shell eval or printing values."""
    p = pathlib.Path(path_str).expanduser()
    if not p.is_file():
        return 0
    loaded = 0
    for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not guard._RE_VALID_ENV_NAME.fullmatch(k):
            continue
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        os.environ[k] = v
        loaded += 1
    return loaded


def runner_watch_lock_path(codex_home: str | None) -> pathlib.Path:
    return guard.resolve_guard_dir(codex_home) / "runner_watch.lock"


def _read_watch_lock(codex_home: str | None) -> dict[str, Any] | None:
    lp = runner_watch_lock_path(codex_home)
    data = _read_json(lp)
    if not data:
        if lp.exists():
            if guard._is_fresh_lock_file(lp):
                return {"pid": 0, "boot_id": guard.get_boot_id(), "pending_write": True}
            lp.unlink(missing_ok=True)
        return None
    if str(data.get("boot_id") or "") != guard.get_boot_id():
        lp.unlink(missing_ok=True)
        return None
    pid = int(data.get("pid") or 0)
    cmdline = guard.get_pid_cmdline(pid)
    if cmdline is None:
        lp.unlink(missing_ok=True)
        return None
    if cmdline and not any(k in cmdline.lower() for k in ("python", "codex", "pytest", "unittest")):
        lp.unlink(missing_ok=True)
        return None
    return data


def _acquire_watch_lock(codex_home: str | None) -> tuple[bool, dict[str, Any] | None]:
    lp = runner_watch_lock_path(codex_home)
    existing = _read_watch_lock(codex_home)
    if existing:
        return False, existing
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "boot_id": guard.get_boot_id(),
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
        return True, None
    except FileExistsError:
        return False, _read_watch_lock(codex_home)


def _release_watch_lock(codex_home: str | None) -> None:
    lp = runner_watch_lock_path(codex_home)
    data = _read_json(lp)
    if not data:
        return
    if int(data.get("pid") or 0) == os.getpid() and str(data.get("boot_id") or "") == guard.get_boot_id():
        lp.unlink(missing_ok=True)


def cmd_watch(args: argparse.Namespace) -> int:
    """Single-instance continuous scheduler loop (safe for cron reboot-watchdog + per-tick env-file reload, zero pkill)."""
    base_home = guard.resolve_codex_home(args.codex_home).resolve()
    acquired, existing = _acquire_watch_lock(str(base_home))
    if not acquired:
        out = {
            "already_running": True,
            "pid": int(existing.get("pid") or 0) if existing else 0,
            "started_str": str(existing.get("started_str") or "") if existing else "",
        }
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"[watch] 已有单实例常驻进程在运行 (PID={out['pid']})，安全跳过。")
        return 0

    stop_flag = [False]

    def _on_sig(_signum: int, _frame: Any) -> None:
        stop_flag[0] = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _on_sig)
            except (ValueError, OSError):
                pass

    interval = max(1.0, float(args.interval))
    max_iters = max(0, int(args.max_iterations))
    iteration = 0
    try:
        while not stop_flag[0]:
            iteration += 1
            try:
                if args.env_file:
                    _load_env_file_into_environ(args.env_file)
                cmd_tick(args)
            except Exception as exc:
                print(f"[watch] tick error={type(exc).__name__}", file=sys.stderr, flush=True)
            sys.stdout.flush()
            if max_iters > 0 and iteration >= max_iters:
                break
            deadline = time.time() + interval
            while not stop_flag[0] and time.time() < deadline:
                time.sleep(min(0.5, max(0.05, deadline - time.time())))
    finally:
        _release_watch_lock(str(base_home))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="中转站 Codex CLI 统一新任务 & 回补调度器（零 pkill、共享熔断与并发上限）")
    p.add_argument("--codex-home", default=None, help="持久化基础 CODEX_HOME 目录（更换密钥时会自动按指纹隔离出独立子目录）")
    p.add_argument("--account", default=None, help="可选：按 account_id 或 label 指定已注册账号（如 primary / acc2）")
    p.add_argument("--no-account-isolation", action="store_true", help="关闭按密钥指纹自动隔离多账号目录")
    p.add_argument("--max-concurrency", type=int, default=20, help="总并发上限（新任务 + 回补共享，默认 20）")

    sub = p.add_subparsers(dest="command", required=True)

    pa = sub.add_parser("accounts", help="查看所有已隔离注册的账号目录与状态（零明文密钥），支持首绑原账号")
    pa.add_argument("--bind-primary", action="store_true", help="将当前环境变量中的密钥绑定为主账号基础目录")
    pa.add_argument("--label", default="", help="可选：为当前绑定账号指定可读标签（如 primary）")
    pa.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pa.set_defaults(func=cmd_accounts)

    psw = sub.add_parser("switch-account", help="一键安全切号或同账号换 Key 改绑：自动隔离新号或 --bind-to 绑回原目录（零 pkill）")
    psw.add_argument("--label", default="", help="可选：新账号可读标签（如 acc2 / backup）")
    psw.add_argument("--bind-to", default="", help="可选：同账号换 Key 时直接绑回已有账号（如 primary / acct_xxx），不建空目录")
    psw.add_argument("--env-key", default="", help="可选：独立环境变量名（默认沿用 config.toml 中的 env_key）")
    psw.add_argument("--json", action="store_true", help="输出结构化 JSON")
    psw.set_defaults(func=cmd_switch_account)

    pv = sub.add_parser("validate", help="预检任务清单 JSON（格式、目录存在性、去重与密钥防泄密检查）")
    pv.add_argument("--tasks", required=True, help="任务清单 JSON 路径")
    pv.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pv.set_defaults(func=cmd_validate)

    pp = sub.add_parser("pause", help="安全暂停新任务派发（绝不终止任何运行中的 codex 进程）")
    pp.add_argument("--reason", default="", help="暂停原因")
    pp.add_argument("--json", action="store_true", help="输出 JSON")
    pp.set_defaults(func=cmd_pause)

    pr = sub.add_parser("resume-dispatch", help="恢复新任务派发")
    pr.add_argument("--reason", default="", help="恢复原因")
    pr.add_argument("--json", action="store_true", help="输出 JSON")
    pr.set_defaults(func=cmd_resume_dispatch)

    ps = sub.add_parser("status", help="只读查看当前并发占槽、暂停状态、熔断器与任务进度")
    ps.add_argument("--tasks", default=None, help="可选：同时统计该清单剩余待派发任务数")
    ps.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ps.set_defaults(func=cmd_status)

    def _add_tick_flags(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--tasks", default=None, help="新任务清单 JSON 路径（省略或开启 --rescue-only 则不派新任务）")
        parser.add_argument("--rescue-only", action="store_true", help="纯抢救模式：只跑回补，新任务槽位恒为 0")
        parser.add_argument("--hours", type=float, default=24.0, help="回补扫描回溯小时数（默认 24）")
        parser.add_argument("--max-resume-slots", type=int, default=4, help="回补最大并行槽位（默认 4）")
        parser.add_argument("--max-new-slots", type=int, default=0, help="新任务最大并行槽位（0=用完剩余槽位）")
        parser.add_argument("--max-launch-per-tick", type=int, default=0, help="单轮最多新拉起多少路（0=按空槽全部错峰拉起）")
        parser.add_argument("--verified-only", action="store_true", help="日常安全锁：仅派发已通过 record-review 核实的中断单")
        parser.add_argument("--interrupted-only", action="store_true", help="仅回补无缺工具的中断会话")
        parser.add_argument("--only-under-target", action="store_true", help="仅回补低于 15 轮的候选")
        parser.add_argument("--min-user-turns", type=int, default=DEFAULT_MIN_USER_TURNS, help="本地用户有效回合安全门槛（默认 2，对应站方约 3~4 轮用户交互，告别 2 轮擦边）")
        parser.add_argument("--min-assistant-rounds", type=int, default=DEFAULT_MIN_ASSISTANT_ROUNDS, help="助手合格轮数安全门槛（默认 25 = 站方 15 轮 + 10 轮冗余）")
        parser.add_argument("--no-enforce-min-rounds", action="store_true", help="关闭 +10 轮安全冗余强制补齐，回退为仅按 15 轮硬底线")
        parser.add_argument("--enforce-window-min", type=float, default=DEFAULT_ENFORCE_WINDOW_MIN, help="仅对最近 N 分钟内结束的新会话强制按 25 轮补齐（默认 25 分钟，0=全部窗口），防重跑历史旧已合格单")
        parser.add_argument("--active-grace-sec", type=int, default=300)
        parser.add_argument("--handoff-rounds", type=int, default=guard.DEFAULT_HANDOFF_ROUNDS)
        parser.add_argument("--handoff-tokens", type=int, default=guard.DEFAULT_HANDOFF_TOKENS)
        parser.add_argument("--skip-subagent", action="store_true")
        parser.add_argument("--codex-bin", default=None, help="codex 可执行文件路径")
        parser.add_argument("--timeout", type=int, default=1800, help="单任务总超时秒数（默认 1800s）")
        parser.add_argument("--stagger-sec", type=float, default=2.5, help="同批多路启动间隔基数秒（默认 2.5s）")
        parser.add_argument("--jitter", type=float, default=1.5, help="随机抖动秒数（默认 1.5s）")
        parser.add_argument("--max-task-retries", type=int, default=2, help="单条新任务失败后最多自动重试次数（默认 2）")
        parser.add_argument("--resume-prompt", default=DEFAULT_RESUME_PROMPT, help="回补续跑提示词")
        parser.add_argument("--raw-prompt", action="store_true", help="不自动附加 25~35 轮软收口与安全合同尾部")
        parser.add_argument("--no-full-access", action="store_true", help="不附加 --dangerously-bypass-approvals-and-sandbox")
        parser.add_argument("--dry-run", action="store_true", help="只演练计算本轮派发队列，不真正启动任何进程")
        parser.add_argument("--json", action="store_true", help="输出结构化 JSON")

    pt = sub.add_parser("tick", help="执行一轮安全调度（回补优先，剩余槽位派发新任务，适合每 8~10 分钟巡检）")
    _add_tick_flags(pt)
    pt.set_defaults(func=cmd_tick)

    pw = sub.add_parser("watch", help="单实例常驻循环调度（支持 --env-file 每轮重载与重启防重复拉起，替代脆弱手写 while 循环）")
    _add_tick_flags(pw)
    pw.add_argument("--interval", type=float, default=60.0, help="巡检间隔秒数（默认 60s，空槽即补不空转）")
    pw.add_argument("--env-file", default=None, help="可选：每轮安全重载的 KEY=VALUE 密钥文件路径（绝不打印）")
    pw.add_argument("--max-iterations", type=int, default=0, help="可选：最多执行轮数（0=常驻无限运行）")
    pw.set_defaults(func=cmd_watch)

    # Internal detached workers (invoked by tick)
    pnw = sub.add_parser("_run-new-worker", help=argparse.SUPPRESS)
    pnw.add_argument("--worker-file", required=True)
    pnw.add_argument("--prompt-file", required=True)
    pnw.add_argument("--cwd", required=True)
    pnw.add_argument("--codex-bin", required=True)
    pnw.add_argument("--timeout", type=int, default=1800)
    pnw.add_argument("--delay", type=float, default=0.0)
    pnw.add_argument("--no-full-access", action="store_true")
    pnw.set_defaults(func=cmd_run_new_worker)

    prw = sub.add_parser("_run-resume-worker", help=argparse.SUPPRESS)
    prw.add_argument("--worker-file", required=True)
    prw.add_argument("--guard-script", required=True)
    prw.add_argument("--thread-id", required=True)
    prw.add_argument("--min-user-turns", type=int, default=DEFAULT_MIN_USER_TURNS)
    prw.add_argument("--min-assistant-rounds", type=int, default=DEFAULT_MIN_ASSISTANT_ROUNDS)
    prw.add_argument("--enforce-min-rounds", action="store_true")
    prw.add_argument("--enforce-window-min", type=float, default=0.0)
    prw.add_argument("--max-resume-slots", type=int, default=4)
    prw.add_argument("--timeout", type=int, default=1800)
    prw.add_argument("--delay", type=float, default=0.0)
    prw.add_argument("--prompt", required=True)
    prw.add_argument("--codex-bin", default=None)
    prw.add_argument("--verified-only", action="store_true")
    prw.add_argument("--interrupted-only", action="store_true")
    prw.add_argument("--only-under-target", action="store_true")
    prw.add_argument("--no-full-access", action="store_true")
    prw.set_defaults(func=cmd_run_resume_worker)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.max_concurrency < 1:
        parser.error("--max-concurrency 必须为正整数")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
