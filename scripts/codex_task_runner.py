#!/usr/bin/env python3
"""
codex_task_runner.py
--------------------
中转站 Codex CLI 统一新任务 & 回补调度脚本（搭配 codex_relay_guard.py 使用）：
  - 与 codex_relay_guard.py 共享总并发槽位、429/403 全局熔断器、env_key 预检与密钥拦截
  - 调度器级原子锁（防多路 cron/手动并发重复占槽）+ 单任务独立状态文件（防高并发写冲突）
  - 彻底无 kill/pkill 逻辑：切换项目或暂停派发只写 control.json，绝不触碰任何运行中的 codex 进程
  - 新任务启动前自动做目录检查、密钥正则预检与 (cwd, prompt) 去重，原样传递真实工程提示词（不追加固定凑轮模板）
  - 默认只恢复真正中途断流/异常中断的会话（INTERRUPTED_RESUMABLE），绝不对已正常收尾会话机械凑轮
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
import threading
import time
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_relay_guard as guard  # noqa: E402

DEFAULT_MIN_USER_TURNS = 1
DEFAULT_MIN_ASSISTANT_ROUNDS = 15
DEFAULT_MAX_TARGET_ROUNDS = 20
DEFAULT_TURN1_STOP_ROUNDS = 30
DEFAULT_MIN_SESSION_TURNS = 2
DEFAULT_IDLE_TIMEOUT_SEC = 420
DEFAULT_SHORT_RESCUE_WINDOW_MIN = 1440.0
DEFAULT_RESUME_COOLDOWN_SEC = 180.0
DEFAULT_FINISH_GRACE_SEC = 60.0
DEFAULT_MAX_TOTAL_RESUMES_PER_THREAD = 3
VALID_REASONING_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "ultra"})
_RE_VALID_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
_RE_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_RE_SESSION_ID_LINE = re.compile(
    r"(?:session[_\s-]*id|thread[_\s-]*id)\s*[:=]\s*['\"]?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

DEFAULT_RESUME_PROMPT = (
    "刚才连接中断，请先运行 git status 与 git diff 检查当前工作区已有的改动和进度，继续完成原任务中尚未完成的实现、回归测试与定向验证，"
    "确认无遗漏问题后输出修改文件清单与实测通过摘要。"
)
DEFAULT_SHORT_FOLLOWUP_PROMPT = (
    "请先运行 git status 与 git diff 复核你刚改动的所有文件，顺着关联调用链逐项排查边界异常、空值与错误处理缺口，"
    "在对应测试文件中补充新的可复现回归用例，运行本模块定向单元测试与轻量静态/类型检查并修通所有报错或告警，最后输出修改文件清单与实测通过日志。"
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
    if lock_boot and not guard.is_same_boot(lock_boot, cur_boot):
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
    if boot_id and not guard.is_same_boot(boot_id, guard.get_boot_id()):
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
            if status == "starting" and wpid == 0 and guard.is_same_boot(wboot, cur_boot) and age <= 10.0:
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
                rec["error_kind"] = "reboot_or_process_gone" if (wboot and not guard.is_same_boot(wboot, cur_boot)) else "worker_exited"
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
        raw_turns = item.get("turns")
        prompt = str(item.get("prompt") or "").strip()
        effort = str(item.get("reasoning_effort") or "").strip().lower()
        model_name = str(item.get("model") or "").strip()
        handoff_file = str(item.get("handoff_file") or "HANDOFF.md").strip()

        if not tid or len(tid) > 80 or not re.fullmatch(r"[A-Za-z0-9._-]+", tid):
            issues.append({"code": "invalid_task_id", "task": f"#{idx}", "message": "id 必须为 1~80 位字母/数字/._-。"})
            continue
        if tid in seen_ids:
            issues.append({"code": "duplicate_task_id", "task": tid, "message": "任务 id 重复。"})
            continue
        seen_ids.add(tid)

        if effort and effort not in VALID_REASONING_EFFORTS:
            issues.append({
                "code": "invalid_reasoning_effort",
                "task": tid,
                "message": f"reasoning_effort 必须为 {sorted(VALID_REASONING_EFFORTS)} 之一。",
            })
            continue
        if model_name and not _RE_VALID_MODEL_NAME.fullmatch(model_name):
            issues.append({
                "code": "invalid_model_name",
                "task": tid,
                "message": "model 名称格式不合法（仅允许字母/数字及 . _ : / -，最长 80 字符）。",
            })
            continue

        turns_list: list[str] = []
        if raw_turns is not None:
            if not isinstance(raw_turns, list) or not (1 <= len(raw_turns) <= 6):
                issues.append({"code": "invalid_turns_list", "task": tid, "message": "turns 必须为包含 1~6 条提示词的非空数组。"})
                continue
            bad_turn = False
            for t_i, raw_t in enumerate(raw_turns, 1):
                t_str = str(raw_t or "").strip()
                if not t_str or len(t_str) < 12:
                    issues.append({"code": "prompt_too_short", "task": tid, "message": f"turns[{t_i}] 过短（至少 12 字真实任务描述）。"})
                    bad_turn = True
                    break
                if guard.detect_secret_hits(t_str) > 0:
                    issues.append({"code": "prompt_secret_blocked", "task": tid, "message": f"turns[{t_i}] 命中疑似密钥/凭据/认证头特征，已禁止派发。"})
                    bad_turn = True
                    break
                turns_list.append(t_str)
            if bad_turn:
                continue
            prompt = turns_list[0]
        else:
            if not prompt or len(prompt) < 12:
                issues.append({"code": "prompt_too_short", "task": tid, "message": "prompt 过短（至少 12 字真实任务描述）。"})
                continue
            if guard.detect_secret_hits(prompt) > 0:
                issues.append({"code": "prompt_secret_blocked", "task": tid, "message": "prompt 命中疑似密钥/凭据/认证头特征，已禁止派发。"})
                continue
            turns_list = [prompt]

        if not cwd:
            issues.append({"code": "missing_cwd", "task": tid, "message": "缺少 cwd 工作目录。"})
            continue
        cwd_path = pathlib.Path(cwd).expanduser()
        if not cwd_path.is_dir():
            issues.append({"code": "cwd_not_found", "task": tid, "message": "cwd 工作目录不存在。"})
            continue

        copyleft = guard.detect_copyleft_license(cwd_path)
        if copyleft:
            issues.append({
                "code": "cwd_copyleft_license_blocked",
                "task": tid,
                "message": f"目标目录检测到 {copyleft} 开源许可，站方将判『开源许可限制，不予采用』且仍消耗额度，已禁止派发。",
            })
            continue
        if guard.check_dotenv_not_gitignored(cwd_path):
            issues.append({
                "code": "cwd_dotenv_not_gitignored",
                "task": tid,
                "message": "目标目录存在未被 .gitignore 排除的 .env 文件，易触发密钥泄露拦截，请先加入 .gitignore 后再派发。",
            })
            continue

        fp = _prompt_fingerprint(str(cwd_path.resolve()), "\n---\n".join(turns_list))
        if fp in seen_fingerprints:
            issues.append({"code": "duplicate_task_content", "task": tid, "message": "与清单内其他任务 cwd+prompt 完全重复（防站方不重复计奖）。"})
            continue
        seen_fingerprints.add(fp)

        valid_tasks.append({
            "id": tid,
            "task_key": f"new_{_task_state_key(tid)}",
            "cwd": str(cwd_path.resolve()),
            "prompt": prompt,
            "turns": turns_list,
            "reasoning_effort": effort,
            "model": model_name,
            "prompt_sha256": fp,
            "handoff_file": handoff_file,
        })

    return valid_tasks, issues


def wrap_task_prompt(task: dict[str, Any], raw_prompt: bool = True) -> str:
    """原样返回规范化空白后的真实工程提示词，不再附加固定模板尾巴或轮数要求。"""
    _ = raw_prompt
    return re.sub(r"[\r\n]+", " ", task["prompt"].strip())


def _clean_turn_prompt(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", text.strip())


def _norm_cwd_key(cwd: str) -> str:
    s = str(cwd or "").strip()
    if not s:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(s)))


def _safe_task_summary(text: str, limit: int = 220) -> str:
    s = _clean_turn_prompt(text)
    if not s or guard.detect_secret_hits(s) > 0:
        return ""
    return (s[:limit].rstrip() + "…") if len(s) > limit else s


def _build_resume_prompt_for_item(
    item: dict[str, Any],
    args: argparse.Namespace,
    *,
    tasks_by_id: dict[str, dict[str, Any]],
    unique_task_by_cwd: dict[str, dict[str, Any]],
    worker_by_tid: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    """Build a concrete, task-grounded, tool-driving resume prompt (zero generic filler).
    Returns (prompt_text, prompt_source).
    """
    is_short = item.get("status") == "NEED_RESUME"
    custom_resume = args.resume_prompt != DEFAULT_RESUME_PROMPT
    if custom_resume:
        return args.resume_prompt, "custom_resume_prompt"

    tid = str(item.get("thread_id") or "").lower()
    wrec = worker_by_tid.get(tid) or {}
    matched_task: dict[str, Any] | None = None
    wid = str(wrec.get("id") or "")
    if wid and wid in tasks_by_id:
        matched_task = tasks_by_id[wid]
    elif item.get("cwd"):
        matched_task = unique_task_by_cwd.get(_norm_cwd_key(str(item.get("cwd") or "")))

    # 1) If matched task has remaining unused V3 multi-turn stages, continue directly with the real next stage!
    turns_pool: list[str] = []
    if matched_task and isinstance(matched_task.get("turns"), list):
        turns_pool = [str(x) for x in matched_task["turns"] if str(x or "").strip()]
    elif isinstance(wrec.get("turns"), list):
        turns_pool = [str(x) for x in wrec["turns"] if str(x or "").strip()]
    comp_turns = int(wrec.get("completed_turns") or 0)
    if len(turns_pool) > 1 and 0 < comp_turns < len(turns_pool):
        nxt = _clean_turn_prompt(turns_pool[comp_turns])
        if nxt and guard.detect_secret_hits(nxt) == 0:
            return nxt, f"task_next_turn_{comp_turns + 1}"

    # 2) Otherwise anchor the follow-up to the exact original task summary so the model performs real tool work
    raw_summary = ""
    if matched_task:
        raw_summary = str(matched_task.get("prompt") or "")
    elif wrec.get("prompt_preview"):
        raw_summary = str(wrec.get("prompt_preview") or "")
    task_summary = _safe_task_summary(raw_summary)

    if task_summary:
        if is_short:
            return (
                f"围绕原任务「{task_summary}」继续深化验证：请先用 git status 与 git diff 复核当前改动，"
                "顺着关联调用链逐项排查边界异常、空值与错误处理缺口，在对应测试文件中补充新的可复现回归用例，"
                "运行本模块定向单元测试与轻量静态/类型检查并修通所有报错或告警，最后输出改动文件清单与实测日志。"
            ), "task_grounded_short_followup"
        return (
            f"刚才处理原任务「{task_summary}」时连接中断：请先用 git status 与 git diff 检查工作区已有改动与进度，"
            "接着继续完成该任务尚未收尾的源码修改、边界回归单测编写与本模块定向测试/静态验证，"
            "修通全部问题后输出改动清单与实测结果。"
        ), "task_grounded_interrupted_resume"

    if is_short:
        return getattr(args, "short_followup_prompt", DEFAULT_SHORT_FOLLOWUP_PROMPT), "default_short_followup"
    return args.resume_prompt, "default_resume_prompt"


def _extract_thread_id_from_output(stdout_text: str, stderr_text: str) -> str:
    """Extract Codex thread_id from --json JSONL stdout or plain CLI stdout/stderr."""
    for line in (stdout_text or "").splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            tid = obj.get("thread_id") or obj.get("session_id")
            if isinstance(tid, str) and _RE_UUID.fullmatch(tid.strip()):
                return tid.strip().lower()
            payload = obj.get("payload")
            if isinstance(payload, dict):
                ptid = payload.get("thread_id") or payload.get("id")
                if isinstance(ptid, str) and _RE_UUID.fullmatch(ptid.strip()):
                    return ptid.strip().lower()
    combined = f"{stdout_text or ''}\n{stderr_text or ''}"
    m = _RE_SESSION_ID_LINE.search(combined)
    if m:
        return m.group(1).lower()
    return ""


def _find_recent_thread_id(codex_home: str | None, cwd: str, started_at: float) -> str:
    """Fallback: locate newly created non-subagent rollout matching cwd after started_at."""
    sdir = guard.resolve_codex_home(codex_home) / "sessions"
    if not sdir.is_dir():
        return ""
    norm_target = os.path.normcase(os.path.normpath(os.path.abspath(cwd)))
    candidates: list[tuple[float, str, bool]] = []
    for fp in sdir.rglob("*.jsonl"):
        try:
            mtime = fp.stat().st_mtime
        except OSError:
            continue
        if mtime < started_at - 3.0:
            continue
        try:
            with fp.open("r", encoding="utf-8", errors="ignore") as fh:
                for _ in range(8):
                    ln = fh.readline()
                    if not ln:
                        break
                    obj = json.loads(ln)
                    if isinstance(obj, dict) and obj.get("type") == "session_meta":
                        pl = obj.get("payload") or {}
                        tid = str(pl.get("id") or "").strip().lower()
                        if not _RE_UUID.fullmatch(tid):
                            break
                        if str(pl.get("source") or "").lower() == "subagent" or pl.get("parent_thread_id"):
                            break
                        rcwd = str(pl.get("cwd") or "")
                        cwd_match = bool(rcwd) and os.path.normcase(os.path.normpath(os.path.abspath(rcwd))) == norm_target
                        candidates.append((mtime, tid, cwd_match))
                        break
        except Exception:
            continue
    if not candidates:
        return ""
    cwd_hits = [c for c in candidates if c[2]]
    pool = cwd_hits if cwd_hits else candidates
    pool.sort(key=lambda x: x[0], reverse=True)
    return pool[0][1]


_CODEX_NO_SUBAGENTS_CACHE: dict[str, bool] = {}


def _codex_supports_no_subagents(codex_bin: str) -> bool:
    key = str(codex_bin or "")
    if key in _CODEX_NO_SUBAGENTS_CACHE:
        return _CODEX_NO_SUBAGENTS_CACHE[key]
    supported = False
    try:
        res = subprocess.run(
            [codex_bin, "exec", "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        supported = "--no-subagents" in (res.stdout or "")
    except Exception:
        supported = False
    _CODEX_NO_SUBAGENTS_CACHE[key] = supported
    return supported


def _inspect_thread_progress(codex_home: str | None, thread_id: str) -> dict[str, Any] | None:
    """Read current assistant_rounds and handoff flags from local rollout without launching any process."""
    if not thread_id:
        return None
    sdir = guard.resolve_codex_home(codex_home) / "sessions"
    if not sdir.is_dir():
        return None
    paths = guard.find_rollouts(sdir, hours=24.0, thread_id=thread_id)
    if not paths:
        return None
    try:
        return guard.inspect_thread_paths(paths, codex_home=codex_home)
    except Exception:
        return None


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
    if getattr(args, "env_file", None):
        _load_env_file_into_environ(args.env_file)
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
    effective_cap = min(args.max_concurrency, int(brk.get("recommended_max_concurrency") or args.max_concurrency)) if brk.get("state") != "HALT_403" else 0

    cur_boot = guard.get_boot_id()
    by_status: dict[str, int] = {}
    stale_prior_boot_count = 0
    new_workers = []
    resume_workers = []
    all_workers_timeline = []
    for w in workers:
        st = str(w.get("status") or "unknown")
        by_status[st] = by_status.get(st, 0) + 1
        is_prior_boot_stale = bool(st == "stale_exited" and w.get("boot_id") and not guard.is_same_boot(str(w.get("boot_id")), cur_boot))
        if is_prior_boot_stale:
            stale_prior_boot_count += 1
        sort_ts = max(float(w.get("finished_at") or 0.0), float(w.get("started_at") or 0.0))
        item_view = {
            "kind": w.get("kind", ""),
            "id": w.get("id", ""),
            "status": st,
            "attempts": int(w.get("attempts") or 0),
            "exit_code": w.get("exit_code"),
            "error_kind": w.get("error_kind", ""),
            "started_str": w.get("started_str", ""),
            "finished_str": w.get("finished_str", ""),
            "_sort_ts": sort_ts,
            "_prior_stale": is_prior_boot_stale,
        }
        if w.get("kind") == "new":
            new_workers.append(item_view)
        elif w.get("kind") == "resume":
            resume_workers.append(item_view)
        all_workers_timeline.append(item_view)

    def _strip_internal(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        ordered = sorted(items, key=lambda x: (x["_sort_ts"], x.get("started_str") or ""), reverse=True)[:limit]
        return [{k: v for k, v in it.items() if not k.startswith("_")} for it in ordered]

    # Transparent resume queue & policy overview (same exact filters as tick/watch)
    short_win = float(getattr(args, "short_rescue_window_min", DEFAULT_SHORT_RESCUE_WINDOW_MIN) or 0.0)
    allow_429_rescue = not bool(getattr(args, "no_under_floor_429_rescue", False))
    allow_mt_trial = not bool(getattr(args, "no_under_floor_missing_tool_trial", False))
    rcool = float(getattr(args, "resume_cooldown_sec", DEFAULT_RESUME_COOLDOWN_SEC) or 0.0)
    fgrace = float(getattr(args, "finish_grace_sec", DEFAULT_FINISH_GRACE_SEC) or 0.0)
    hours_win = float(getattr(args, "hours", 24.0) or 24.0)
    resume_overview: dict[str, Any] = {
        "short_rescue_enabled": short_win > 0.0,
        "short_rescue_window_min": short_win,
        "under_floor_429_rescue_enabled": allow_429_rescue,
        "under_floor_missing_tool_trial_enabled": allow_mt_trial,
        "resume_cooldown_sec": rcool,
        "finish_grace_sec": fgrace,
        "candidates_total": 0,
        "eligible_now": 0,
        "blocked_by_reason": {},
        "unrecoverable_retry_cap": 0,
    }
    if eff_exists and (pathlib.Path(eff_home) / "sessions").is_dir():
        try:
            st_plan_ns = argparse.Namespace(
                codex_home=eff_home,
                min_user_turns=DEFAULT_MIN_USER_TURNS,
                min_assistant_rounds=DEFAULT_MIN_ASSISTANT_ROUNDS,
                enforce_min_rounds=False,
                enforce_window_min=0.0,
                max_concurrency=args.max_concurrency,
                active_grace_sec=300,
                handoff_rounds=guard.DEFAULT_HANDOFF_ROUNDS,
                handoff_tokens=guard.DEFAULT_HANDOFF_TOKENS,
                skip_subagent=False,
                hours=hours_win,
                verified_only=False,
                only_under_target=False,
                interrupted_only=True,
                allow_fresh_short_min=short_win,
                allow_under_floor_429_rescue=allow_429_rescue,
                allow_under_floor_missing_tool_trial=allow_mt_trial,
                resume_cooldown_sec=rcool,
                finish_grace_sec=fgrace,
                audit_only=False,
                audit_summary=False,
                max_resume_slots=0,
                reboot_warmup_concurrency=args.max_concurrency,
            )
            st_plan, _ = guard._build_plan_payload(st_plan_ns, after_reboot=False, purged_locks=0)
            unrec_bd = st_plan.get("unrecoverable_breakdown") or {}
            resume_overview.update({
                "candidates_total": int(st_plan.get("total_resumable_candidates") or 0),
                "eligible_now": int(st_plan.get("eligible_resume_count") or 0),
                "blocked_by_reason": dict(st_plan.get("review_counts") or {}),
                "unrecoverable_retry_cap": int(unrec_bd.get("retry_cap") or 0),
            })
        except Exception:
            pass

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

    current_boot_timeline = [w for w in all_workers_timeline if not w["_prior_stale"]]
    payload = {
        "boot_id": cur_boot,
        "account": _account_summary(acct),
        "paused": ctrl["paused"],
        "pause_reason": ctrl["reason"],
        "breaker": brk,
        "effective_max_concurrency": effective_cap,
        "live_codex_procs": len(active_procs),
        "active_resume_locks": len(reserved),
        "active_resume_locks_all_accounts": len(reserved_all),
        "active_global_slots": len(slot_recs),
        "occupied_total_slots": occupied,
        "worker_counts": by_status,
        "stale_exited_prior_boot_count": stale_prior_boot_count,
        "resume_overview": resume_overview,
        "manifest": manifest_summary,
        "recent_all_workers": _strip_internal(current_boot_timeline or all_workers_timeline, 20),
        "recent_new_workers": _strip_internal(new_workers, 20),
        "recent_resume_workers": _strip_internal(resume_workers, 10),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        aid = acct.get("account_id") or "-"
        lbl = acct.get("label") or ""
        lbl_tag = f"({lbl})" if lbl and lbl != aid else ""
        print(
            f"[status] account={aid}{lbl_tag} [{acct.get('reason','')}] | paused={ctrl['paused']} | "
            f"breaker={brk['state']}(cap={effective_cap}) | "
            f"occupied={occupied}/{effective_cap} (codex={len(active_procs)}, locks={len(reserved)}, starting={extra}) | "
            f"resume_eligible={resume_overview['eligible_now']}/{resume_overview['candidates_total']} "
            f"(blocked={resume_overview['blocked_by_reason'] or '无'}, short_win={int(short_win)}m) | "
            f"workers={by_status}"
        )
    return 0


def cmd_tick(
    args: argparse.Namespace,
    _summary_out: dict[str, Any] | None = None,
    _max_new_this_tick: int | None = None,
) -> int:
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
        # 始终保持 only_interrupted=True（绝不卸掉缺工具历史与末轮 429 保护）；
        # 同时默认开启 24 小时短会话回补窗口（allow_fresh_short_min=1440），确保 24 小时内所有严格 < 15 轮且可救的短单均按 EDF 优先回补，
        # 绝不重跑 >= 15 轮已合格单，并受零进展立即熔断 + 冷却 + 总次数封顶保护。
        only_interrupted = True
        allow_429_rescue = (not args.verified_only) and (not bool(getattr(args, "no_under_floor_429_rescue", False)))
        allow_mt_trial = (
            (not args.verified_only)
            and (not args.interrupted_only)
            and (not bool(getattr(args, "no_under_floor_missing_tool_trial", False)))
        )
        short_win_raw = float(getattr(args, "short_rescue_window_min", DEFAULT_SHORT_RESCUE_WINDOW_MIN) or 0.0)
        if args.verified_only or args.interrupted_only:
            allow_fresh_short_min = 0.0
        elif getattr(args, "include_closed_short", False):
            allow_fresh_short_min = max(DEFAULT_SHORT_RESCUE_WINDOW_MIN, short_win_raw)
        else:
            allow_fresh_short_min = max(0.0, short_win_raw)
        if eff_exists:
            plan_ns = argparse.Namespace(
                codex_home=eff_home,
                min_user_turns=args.min_user_turns,
                min_assistant_rounds=args.min_assistant_rounds,
                enforce_min_rounds=False,
                enforce_window_min=0.0,
                max_concurrency=args.max_concurrency,
                active_grace_sec=args.active_grace_sec,
                handoff_rounds=args.handoff_rounds,
                handoff_tokens=args.handoff_tokens,
                skip_subagent=args.skip_subagent,
                hours=args.hours,
                verified_only=args.verified_only,
                only_under_target=args.only_under_target,
                interrupted_only=only_interrupted,
                allow_fresh_short_min=allow_fresh_short_min,
                allow_under_floor_429_rescue=allow_429_rescue,
                allow_under_floor_missing_tool_trial=allow_mt_trial,
                resume_cooldown_sec=float(getattr(args, "resume_cooldown_sec", DEFAULT_RESUME_COOLDOWN_SEC) or 0.0),
                finish_grace_sec=float(getattr(args, "finish_grace_sec", DEFAULT_FINISH_GRACE_SEC) or 0.0),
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

        # 2) Load manifest for task-grounded resume prompts AND (when permitted) new task dispatch
        manifest_issues: list[dict[str, str]] = []
        manifest_tasks: list[dict[str, Any]] = []
        if args.tasks:
            manifest_tasks, manifest_issues = load_tasks_manifest(args.tasks)

        tasks_by_id = {t["id"]: t for t in manifest_tasks}
        cwd_buckets: dict[str, list[dict[str, Any]]] = {}
        for t in manifest_tasks:
            ck = _norm_cwd_key(t["cwd"])
            if ck:
                cwd_buckets.setdefault(ck, []).append(t)
        unique_task_by_cwd = {ck: lst[0] for ck, lst in cwd_buckets.items() if len(lst) == 1}
        worker_by_tid = {
            str(w.get("thread_id") or "").lower(): w
            for w in (workers + sib_workers)
            if w.get("kind") == "new" and str(w.get("thread_id") or "").strip()
        }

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
            tasks = manifest_tasks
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
                # If a prior worker already produced a real Codex thread (e.g., interrupted after Turn 1 or rebooted),
                # let codex_relay_guard.py rescue that thread instead of spawning a duplicate brand-new session.
                if prev and (str(prev.get("thread_id") or "").strip() or int(prev.get("completed_turns") or 0) >= 1):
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
            if _max_new_this_tick is not None:
                new_budget = min(new_budget, max(0, _max_new_this_tick))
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
            resume_prompt_for_item, prompt_src = _build_resume_prompt_for_item(
                item,
                args,
                tasks_by_id=tasks_by_id,
                unique_task_by_cwd=unique_task_by_cwd,
                worker_by_tid=worker_by_tid,
            )
            matched_w = worker_by_tid.get(tid.lower())
            matched_t = (
                tasks_by_id.get(str(matched_w.get("id") or ""))
                if matched_w
                else None
            ) or unique_task_by_cwd.get(_norm_cwd_key(str(item.get("cwd") or "")))
            resume_model = str(
                getattr(args, "model", "")
                or (matched_w.get("model") if matched_w else "")
                or (matched_t.get("model") if matched_t else "")
                or ""
            ).strip()
            resume_effort = str(
                getattr(args, "reasoning_effort", "")
                or (matched_w.get("reasoning_effort") if matched_w else "")
                or (matched_t.get("reasoning_effort") if matched_t else "")
                or ""
            ).strip().lower()
            if not args.dry_run:
                prev_r = _read_json(wpath) or {}
                r_attempts = int(prev_r.get("attempts") or 0) + 1
                _atomic_write_json(wpath, {
                    "kind": "resume",
                    "id": guard._short_thread(tid),
                    "thread_id": tid.lower(),
                    "status": "starting",
                    "boot_id": guard.get_boot_id(),
                    "worker_pid": 0,
                    "codex_pid": 0,
                    "prompt_source": prompt_src,
                    "started_at": time.time(),
                    "started_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "attempts": r_attempts,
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
                    "--max-resume-slots", str(args.max_resume_slots),
                    "--timeout", str(args.timeout),
                    "--delay", str(delay),
                    "--prompt", resume_prompt_for_item,
                    "--allow-fresh-short-min", str(allow_fresh_short_min),
                    "--resume-cooldown-sec", str(float(getattr(args, "resume_cooldown_sec", DEFAULT_RESUME_COOLDOWN_SEC) or 0.0)),
                    "--finish-grace-sec", str(float(getattr(args, "finish_grace_sec", DEFAULT_FINISH_GRACE_SEC) or 0.0)),
                    "--max-total-resumes-per-thread", str(int(getattr(args, "max_total_resumes_per_thread", DEFAULT_MAX_TOTAL_RESUMES_PER_THREAD) or 3)),
                ])
                if codex_bin:
                    wcmd.extend(["--codex-bin", codex_bin])
                if resume_model:
                    wcmd.extend(["--model", resume_model])
                if resume_effort:
                    wcmd.extend(["--reasoning-effort", resume_effort])
                if args.verified_only:
                    wcmd.append("--verified-only")
                if only_interrupted:
                    wcmd.append("--interrupted-only")
                if allow_429_rescue:
                    wcmd.append("--allow-under-floor-429-rescue")
                if allow_mt_trial:
                    wcmd.append("--allow-under-floor-missing-tool-trial")
                if args.only_under_target:
                    wcmd.append("--only-under-target")
                if args.no_full_access:
                    wcmd.append("--no-full-access")
                if getattr(args, "allow_subagents", False):
                    wcmd.append("--allow-subagents")
                _spawn_detached(wcmd, env)
            dispatched_resumes.append({
                "thread": guard._short_thread(tid),
                "status": item["status"],
                "assistant_rounds": item["assistant_rounds"],
                "prompt_source": prompt_src,
                "delay_sec": delay,
            })

        for task in selected_new:
            wpath = worker_file_path(eff_home, task["task_key"])
            prev = _read_json(wpath) or {}
            attempts = int(prev.get("attempts") or 0) + 1
            delay = round(stagger_idx * args.stagger_sec + random.uniform(0.0, args.jitter), 2) if (args.stagger_sec > 0 or args.jitter > 0) else 0.0
            stagger_idx += 1
            task_turns = [_clean_turn_prompt(t) for t in (task.get("turns") or [wrap_task_prompt(task, raw_prompt=args.raw_prompt)])]
            eff_effort = str(task.get("reasoning_effort") or getattr(args, "reasoning_effort", "") or "").strip().lower()
            eff_model = str(task.get("model") or getattr(args, "model", "") or "").strip()
            if not args.dry_run:
                prompt_tmp_dir = guard.resolve_guard_dir(eff_home) / "runner_prompts"
                prompt_tmp_dir.mkdir(parents=True, exist_ok=True)
                pfile = prompt_tmp_dir / f"{task['task_key']}.json"
                pfile.write_text(
                    json.dumps({"turns": task_turns, "reasoning_effort": eff_effort, "model": eff_model}, ensure_ascii=False),
                    encoding="utf-8",
                )
                if os.name != "nt":
                    try:
                        os.chmod(pfile, 0o600)
                    except OSError:
                        pass
                _atomic_write_json(wpath, {
                    "kind": "new",
                    "id": task["id"],
                    "task_key": task["task_key"],
                    "cwd": task["cwd"],
                    "prompt_sha256": task["prompt_sha256"],
                    "prompt_preview": _safe_task_summary(task["prompt"]),
                    "turns": task_turns if all(guard.detect_secret_hits(x) == 0 for x in task_turns) else [],
                    "status": "starting",
                    "boot_id": guard.get_boot_id(),
                    "worker_pid": 0,
                    "codex_pid": 0,
                    "thread_id": "",
                    "total_turns": len(task_turns),
                    "completed_turns": 0,
                    "reasoning_effort": eff_effort,
                    "model": eff_model,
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
                    "--max-target-rounds", str(getattr(args, "max_target_rounds", DEFAULT_MAX_TARGET_ROUNDS)),
                    "--turn1-stop-rounds", str(getattr(args, "turn1_stop_rounds", DEFAULT_TURN1_STOP_ROUNDS)),
                    "--min-session-turns", str(getattr(args, "min_session_turns", DEFAULT_MIN_SESSION_TURNS)),
                    "--idle-timeout", str(getattr(args, "idle_timeout", DEFAULT_IDLE_TIMEOUT_SEC)),
                ])
                if eff_effort:
                    wcmd.extend(["--reasoning-effort", eff_effort])
                if eff_model:
                    wcmd.extend(["--model", eff_model])
                if args.no_full_access:
                    wcmd.append("--no-full-access")
                if getattr(args, "allow_subagents", False):
                    wcmd.append("--allow-subagents")
                _spawn_detached(wcmd, env)
            dispatched_new.append({
                "id": task["id"],
                "turns": len(task_turns),
                "reasoning_effort": eff_effort,
                "model": eff_model,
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
            "resume_policy": {
                "short_rescue_enabled": allow_fresh_short_min > 0.0,
                "short_rescue_window_min": allow_fresh_short_min,
                "under_floor_429_rescue_enabled": allow_429_rescue,
                "under_floor_missing_tool_trial_enabled": allow_mt_trial,
                "resume_cooldown_sec": float(getattr(args, "resume_cooldown_sec", DEFAULT_RESUME_COOLDOWN_SEC) or 0.0),
                "finish_grace_sec": float(getattr(args, "finish_grace_sec", DEFAULT_FINISH_GRACE_SEC) or 0.0),
            },
            "resume_candidates_total": int(plan.get("total_resumable_candidates") or 0),
            "resume_queue_available": len(resume_candidates),
            "resume_blocked_by_reason": dict(plan.get("review_counts") or {}),
            "dispatched_resumes": dispatched_resumes,
            "pending_new_tasks_before_tick": pending_count,
            "dispatched_new_tasks": dispatched_new,
            "new_task_block_reason": new_block_reason,
            "manifest_issue_count": len(manifest_issues),
        }
        if isinstance(_summary_out, dict):
            _summary_out.clear()
            _summary_out.update(out)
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


def _ensure_agents_md(codex_home: str | None) -> bool:
    """Seed templates/AGENTS.pirten.md into an isolated CODEX_HOME if AGENTS.md is missing (never overwrites)."""
    if not codex_home:
        return False
    try:
        dst = pathlib.Path(codex_home).expanduser() / "AGENTS.md"
        if dst.is_file():
            return False
        src = SCRIPT_DIR.parent / "templates" / "AGENTS.pirten.md"
        if not src.is_file():
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return True
    except OSError:
        return False


def _communicate_with_idle_timeout(
    proc: subprocess.Popen[str],
    *,
    total_timeout_sec: float,
    idle_timeout_sec: float,
    codex_home: str | None,
    cwd: str,
    turn_started: float,
    known_tid: str = "",
) -> tuple[int, str, str, str]:
    """Run proc until completion, total timeout, or stream-stall idle timeout (zero stdout/stderr AND zero rollout growth)."""
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    state: dict[str, Any] = {
        "last_activity": time.monotonic(),
        "tid": known_tid,
        "rollout_size": -1,
    }
    lock = threading.Lock()

    def _reader(stream: Any, bucket: list[str], track_tid: bool) -> None:
        if stream is None:
            return
        try:
            for chunk in iter(stream.readline, ""):
                if not chunk:
                    break
                bucket.append(chunk)
                with lock:
                    state["last_activity"] = time.monotonic()
                    if track_tid and not state["tid"]:
                        found = _extract_thread_id_from_output(chunk, "")
                        if found:
                            state["tid"] = found
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_reader, args=(proc.stdout, out_chunks, True), daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr, err_chunks, False), daemon=True)
    t_out.start()
    t_err.start()

    start_mono = time.monotonic()
    total_deadline = start_mono + max(5.0, float(total_timeout_sec))
    timed_out_kind = ""
    poll_interval = min(1.0, max(0.05, idle_timeout_sec / 6.0)) if idle_timeout_sec > 0 else 0.5
    last_rollout_check = 0.0

    while True:
        rc = proc.poll()
        if rc is not None:
            break
        now_m = time.monotonic()
        if now_m >= total_deadline:
            timed_out_kind = "timeout"
            break
        if idle_timeout_sec > 0:
            with lock:
                last_act = float(state["last_activity"])
                cur_tid = str(state["tid"] or "")
            if (now_m - last_act) >= idle_timeout_sec:
                # Re-check rollout file byte growth before declaring stall (covers non-JSON silent tool writes)
                if now_m - last_rollout_check >= min(2.0, poll_interval):
                    last_rollout_check = now_m
                    tid_probe = cur_tid or _find_recent_thread_id(codex_home, cwd, turn_started)
                    if tid_probe:
                        sdir = guard.resolve_codex_home(codex_home) / "sessions"
                        rpaths = guard.find_rollouts(sdir, hours=24.0, thread_id=tid_probe) if sdir.is_dir() else []
                        if rpaths:
                            try:
                                sz = sum(p.stat().st_size for p in rpaths if p.is_file())
                            except OSError:
                                sz = -1
                            with lock:
                                if not state["tid"]:
                                    state["tid"] = tid_probe
                                if sz > 0 and state["rollout_size"] >= 0 and sz > state["rollout_size"]:
                                    state["rollout_size"] = sz
                                    state["last_activity"] = now_m
                                    continue
                                if sz > 0 and state["rollout_size"] < 0:
                                    state["rollout_size"] = sz
                with lock:
                    still_idle = (time.monotonic() - float(state["last_activity"])) >= idle_timeout_sec
                if still_idle:
                    timed_out_kind = "stream_stall_timeout"
                    break
        time.sleep(poll_interval)

    if timed_out_kind:
        proc.terminate()
        try:
            proc.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        rc_final = 124
    else:
        rc_final = int(proc.returncode or 0)

    t_out.join(timeout=3.0)
    t_err.join(timeout=3.0)
    return rc_final, "".join(out_chunks), "".join(err_chunks), timed_out_kind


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

        worker_tmp: pathlib.Path | None = None
        try:
            _ensure_agents_md(args.codex_home)
            raw_payload = pfile.read_text(encoding="utf-8")
            turns_list: list[str] = []
            payload_effort = ""
            payload_model = ""
            if raw_payload.lstrip().startswith("{"):
                try:
                    parsed = json.loads(raw_payload)
                    if isinstance(parsed, dict) and isinstance(parsed.get("turns"), list):
                        turns_list = [_clean_turn_prompt(str(x)) for x in parsed["turns"] if str(x or "").strip()]
                        payload_effort = str(parsed.get("reasoning_effort") or "").strip().lower()
                        payload_model = str(parsed.get("model") or "").strip()
                except ValueError:
                    turns_list = []
            if not turns_list:
                turns_list = [raw_payload]

            effort = str(getattr(args, "reasoning_effort", "") or payload_effort or "").strip().lower()
            model_name = str(getattr(args, "model", "") or payload_model or "").strip()
            max_target_rounds = max(0, int(getattr(args, "max_target_rounds", DEFAULT_MAX_TARGET_ROUNDS)))
            turn1_stop_rounds = max(0, int(getattr(args, "turn1_stop_rounds", DEFAULT_TURN1_STOP_ROUNDS)))
            min_session_turns = max(1, int(getattr(args, "min_session_turns", DEFAULT_MIN_SESSION_TURNS)))
            idle_timeout_sec = max(0.0, float(getattr(args, "idle_timeout", DEFAULT_IDLE_TIMEOUT_SEC)))
            timed_out_kind = ""
            is_multi_turn = len(turns_list) > 1

            env = os.environ.copy()
            if args.codex_home:
                env["CODEX_HOME"] = str(guard.resolve_codex_home(args.codex_home))
            worker_tmp = guard.prepare_child_tmp_env(env, args.codex_home, args.cwd)

            deadline = time.time() + max(30, int(args.timeout))
            thread_id = ""
            rc = 0
            combined = ""
            err_text = ""
            completed_turns = 0
            early_stop_reason = ""
            last_assistant_rounds = 0

            for turn_idx, turn_prompt in enumerate(turns_list, 1):
                if turn_idx > 1:
                    # Re-check shared 403/429 breaker before every follow-up turn
                    brk_mid = guard.load_breaker(args.codex_home, args.max_concurrency)
                    if brk_mid["state"] in ("HALT_403", "COOLDOWN_429"):
                        rc = 8 if brk_mid["state"] == "HALT_403" else 7
                        combined = f"breaker_{brk_mid['state'].lower()}"
                        err_text = combined
                        break
                    # Check rollout rounds: hard safety caps always stop; target_rounds soft cap stops only after min_session_turns (>=2)
                    prog = _inspect_thread_progress(args.codex_home, thread_id)
                    if prog:
                        last_assistant_rounds = int(prog.get("assistant_rounds") or 0)
                        rec["last_assistant_rounds"] = last_assistant_rounds
                        hard_cap = bool(
                            prog.get("handoff_recommended")
                            or prog.get("capped_100")
                            or prog.get("context_wall_hit")
                        )
                        turn1_cap = (
                            turn1_stop_rounds > 0
                            and completed_turns == 1
                            and last_assistant_rounds > turn1_stop_rounds
                        )
                        soft_cap = (
                            max_target_rounds > 0
                            and last_assistant_rounds >= max_target_rounds
                            and completed_turns >= min_session_turns
                        )
                        if hard_cap or turn1_cap or soft_cap:
                            early_stop_reason = (
                                "handoff_or_context_cap"
                                if hard_cap
                                else ("turn1_rounds_cap_reached" if turn1_cap else "target_rounds_reached")
                            )
                            rc = 0
                            break

                remaining_sec = deadline - time.time()
                if remaining_sec < 10.0:
                    rc = 124
                    break

                turn_started = time.time()
                if turn_idx == 1:
                    cmd = [args.codex_bin, "exec", "-C", args.cwd, "--skip-git-repo-check"]
                    if is_multi_turn:
                        cmd.append("--json")
                    if model_name:
                        cmd.extend(["-m", model_name])
                    if effort:
                        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
                    if not getattr(args, "allow_subagents", False):
                        cmd.extend(["-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"])
                        if _codex_supports_no_subagents(args.codex_bin):
                            cmd.append("--no-subagents")
                    if not args.no_full_access:
                        cmd.append("--dangerously-bypass-approvals-and-sandbox")
                    cmd.append(turn_prompt)
                    popen_cwd = None
                else:
                    cmd = [args.codex_bin, "exec", "resume", thread_id, "--skip-git-repo-check"]
                    if model_name:
                        cmd.extend(["-m", model_name])
                    if effort:
                        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
                    if not getattr(args, "allow_subagents", False):
                        cmd.extend(["-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"])
                    if not args.no_full_access:
                        cmd.append("--dangerously-bypass-approvals-and-sandbox")
                    cmd.append(turn_prompt)
                    popen_cwd = args.cwd

                proc = subprocess.Popen(
                    cmd,
                    cwd=popen_cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                guard.update_concurrency_slot_pid(slot_path, int(proc.pid))
                rec["status"] = "running"
                rec["codex_pid"] = int(proc.pid)
                rec["current_turn"] = turn_idx
                rec["total_turns"] = len(turns_list)
                _atomic_write_json(wpath, rec)

                rc, stdout, stderr, turn_timeout_kind = _communicate_with_idle_timeout(
                    proc,
                    total_timeout_sec=remaining_sec,
                    idle_timeout_sec=idle_timeout_sec,
                    codex_home=args.codex_home,
                    cwd=args.cwd,
                    turn_started=turn_started,
                    known_tid=thread_id,
                )
                if turn_timeout_kind:
                    timed_out_kind = turn_timeout_kind

                combined = f"{stdout or ''}\n{stderr or ''}"
                err_text = guard.extract_cli_error_text(stdout, stderr)
                if rc != 0:
                    if not thread_id:
                        thread_id = _extract_thread_id_from_output(stdout or "", stderr or "")
                        if not thread_id:
                            thread_id = _find_recent_thread_id(args.codex_home, args.cwd, turn_started)
                        if thread_id:
                            rec["thread_id"] = thread_id
                    break

                completed_turns = turn_idx
                rec["completed_turns"] = completed_turns
                if turn_idx == 1 and is_multi_turn:
                    thread_id = _extract_thread_id_from_output(stdout or "", stderr or "")
                    if not thread_id:
                        thread_id = _find_recent_thread_id(args.codex_home, args.cwd, turn_started)
                    rec["thread_id"] = thread_id
                    _atomic_write_json(wpath, rec)
                    if not thread_id:
                        early_stop_reason = "thread_id_unavailable"
                        break
                else:
                    _atomic_write_json(wpath, rec)
            if rc == 0 and thread_id:
                final_prog = _inspect_thread_progress(args.codex_home, thread_id)
                if final_prog:
                    rec["last_assistant_rounds"] = int(final_prog.get("assistant_rounds") or 0)
        finally:
            guard.cleanup_child_tmp_dir(worker_tmp)
            guard.release_concurrency_slot(slot_path)

        err_kind = "" if rc == 0 else ((timed_out_kind or "timeout") if rc == 124 else guard._classify_cli_failure(err_text))

        if rc == 0:
            guard.record_success(args.codex_home, args.max_concurrency)
            rec["status"] = "done"
            if early_stop_reason:
                rec["early_stop_reason"] = early_stop_reason
        else:
            fail_prog = _inspect_thread_progress(args.codex_home, thread_id) if thread_id else None
            rollout_secret_tainted = bool(
                fail_prog
                and (
                    int(fail_prog.get("secret_hit_lines") or 0) > 0
                    or bool(fail_prog.get("relay_secret_rejected"))
                    or str(fail_prog.get("status") or "") == "SECRET_TAINTED"
                )
            )
            rollout_session_blocked = bool(fail_prog and fail_prog.get("session_policy_blocked"))
            rollout_internal_blocked = bool(fail_prog and fail_prog.get("internal_project_blocked"))
            rollout_capped = bool(fail_prog and fail_prog.get("capped_100"))
            rollout_tail_err = str((fail_prog or {}).get("tail_error") or "")

            if guard.RE_CAPPED_100.search(err_text) or rollout_capped:
                # 站方单会话上限（80 助手轮 / 95 次调用 / assistant_turns_limit）：
                # 非账号限额，绝不触发 429/403 熔断也不重试；若已达 15 轮则正常封存为 done。
                if thread_id:
                    guard.mark_unrecoverable(
                        args.codex_home,
                        thread_id,
                        "已达中转站单会话上限(80助手轮/95次调用)，永久封存跳过",
                        kind="capped_100",
                    )
                cur_rounds = max(last_assistant_rounds, int((fail_prog or {}).get("assistant_rounds") or 0))
                if cur_rounds > 0:
                    rec["last_assistant_rounds"] = cur_rounds
                if cur_rounds >= guard.ASSISTANT_FLOOR:
                    guard.record_success(args.codex_home, args.max_concurrency)
                    rec["status"] = "done"
                    rec["early_stop_reason"] = "session_cap_80_95"
                    err_kind = ""
                    rc = 0
                else:
                    rec["attempts"] = 999
                    err_kind = "capped_100"
                    rec["status"] = "failed"
            elif guard.RE_INTERNAL_PROJECT_BLOCKED.search(err_text) or rollout_internal_blocked:
                # 站方「检测到企业内部项目」：单会话停用，绝不重试，也不触发全局 HALT_403 停机！
                rec["attempts"] = 999
                err_kind = "internal_project_blocked"
                if thread_id:
                    guard.mark_unrecoverable(
                        args.codex_home,
                        thread_id,
                        "中转站检测到企业内部项目/内网特征，已停止该会话并永久跳过",
                        kind="internal_project_blocked",
                    )
                rec["status"] = "failed"
            elif guard.RE_403_SESSION_BLOCKED.search(err_text) or rollout_session_blocked:
                # 单会话被中转站安全策略屏蔽（官方明确“不影响其他会话”）：绝不触发全局 HALT_403 停机！
                # 仅封顶当前任务重试次数并将对应线程拉黑跳过。
                rec["attempts"] = 999
                err_kind = "session_policy_blocked"
                if thread_id:
                    guard.mark_unrecoverable(
                        args.codex_home,
                        thread_id,
                        "中转站 403 单会话安全策略屏蔽（不影响其他会话），永久跳过",
                        kind="session_policy_blocked",
                    )
                rec["status"] = "failed"
            elif guard.RE_RELAY_SECRET_ERROR.search(err_text) or rollout_secret_tainted:
                # 站方密钥/认证头前置拦截（含“请求已拦截，未转发”及 rollout 凭据污染）：
                # 绝不触发全局 HALT_403，也绝不退回 attempts 原地二次重试！
                rec["attempts"] = 999
                err_kind = "relay_secret" if (guard.RE_RELAY_SECRET_ERROR.search(err_text) or bool((fail_prog or {}).get("relay_secret_rejected"))) else "secret_tainted"
                if thread_id:
                    guard.mark_unrecoverable(
                        args.codex_home,
                        thread_id,
                        "中转站密钥/凭据拦截或 rollout 检出凭据污染，永久停止重试",
                        kind="relay_secret",
                    )
                rec["status"] = "failed"
            elif guard.RE_403_401.search(err_text) and rollout_tail_err not in ("relay_secret", "session_blocked", "internal_project", "capped_100", "stream", "timeout", "cancelled"):
                if guard.RE_403_AUTO_REVIEW.search(err_text):
                    guard.trip_403(args.codex_home, f"new_task={rec.get('id', '')} 触发 403 自动审批被拒(codex-auto-review)")
                else:
                    guard.trip_403(args.codex_home, f"new_task={rec.get('id', '')} 触发 403/401")
                rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
                rec["status"] = "failed"
            elif guard.RE_429.search(err_text) and rollout_tail_err not in ("relay_secret", "session_blocked", "internal_project", "capped_100"):
                sub_429 = guard.classify_429_subtype(err_text)
                guard.trip_429(
                    args.codex_home,
                    f"new_task={rec.get('id', '')} 触发 {sub_429}",
                    args.max_concurrency,
                    subtype=sub_429,
                )
                rec["attempts"] = max(0, int(rec.get("attempts") or 1) - 1)
                rec["status"] = "failed"
            else:
                rec["status"] = "failed"
        rec.update(
            exit_code=rc,
            error_kind=err_kind,
            completed_turns=completed_turns,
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
    if getattr(args, "allow_under_floor_429_rescue", False):
        cmd.append("--allow-under-floor-429-rescue")
    if getattr(args, "allow_under_floor_missing_tool_trial", False):
        cmd.append("--allow-under-floor-missing-tool-trial")
    fresh_short = float(getattr(args, "allow_fresh_short_min", 0.0) or 0.0)
    if fresh_short > 0.0:
        cmd.extend(["--allow-fresh-short-min", str(fresh_short)])
    rcool = float(getattr(args, "resume_cooldown_sec", 0.0) or 0.0)
    if rcool > 0.0:
        cmd.extend(["--resume-cooldown-sec", str(rcool)])
    fgrace = float(getattr(args, "finish_grace_sec", 0.0) or 0.0)
    if fgrace > 0.0:
        cmd.extend(["--finish-grace-sec", str(fgrace)])
    if args.only_under_target:
        cmd.append("--only-under-target")
    if args.no_full_access:
        cmd.append("--no-full-access")
    if getattr(args, "allow_subagents", False):
        cmd.append("--allow-subagents")
    cmd.extend([
        "--max-resume-slots", str(args.max_resume_slots),
        "--max-total-resumes-per-thread", str(int(getattr(args, "max_total_resumes_per_thread", DEFAULT_MAX_TOTAL_RESUMES_PER_THREAD) or 3)),
        "--timeout", str(args.timeout),
        "--jitter", "0",
        "--prompt", args.prompt,
    ])
    if args.codex_bin:
        cmd.extend(["--codex-bin", args.codex_bin])
    if getattr(args, "model", ""):
        cmd.extend(["--model", args.model])
    if getattr(args, "reasoning_effort", ""):
        cmd.extend(["--reasoning-effort", args.reasoning_effort])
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
    lock_boot = str(data.get("boot_id") or "")
    if lock_boot and not guard.is_same_boot(lock_boot, guard.get_boot_id()):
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
    max_new_tasks = max(0, int(getattr(args, "max_new_tasks", 0) or 0))
    stop_when_idle = bool(getattr(args, "stop_when_idle", False))
    dispatched_new_total = 0
    iteration = 0
    exit_code = 0
    try:
        while not stop_flag[0]:
            iteration += 1
            tick_summary: dict[str, Any] = {}
            tick_rc = 0
            try:
                if args.env_file:
                    _load_env_file_into_environ(args.env_file)
                tick_args = argparse.Namespace(**vars(args))
                tick_new_cap: int | None = None
                if max_new_tasks > 0:
                    remaining_new = max(0, max_new_tasks - dispatched_new_total)
                    if remaining_new <= 0:
                        tick_args.rescue_only = True
                        tick_new_cap = 0
                    else:
                        tick_new_cap = remaining_new
                tick_rc = cmd_tick(tick_args, _summary_out=tick_summary, _max_new_this_tick=tick_new_cap)
                dispatched_new_total += len(tick_summary.get("dispatched_new_tasks") or [])
            except Exception as exc:
                print(f"[watch] tick error={type(exc).__name__}", file=sys.stderr, flush=True)
            sys.stdout.flush()

            if tick_rc == 8 and (stop_when_idle or max_new_tasks > 0):
                print("[watch] 检测到全局硬停机(HALT_403)，有界后台巡检立即退出等待人工核实。", file=sys.stderr, flush=True)
                exit_code = 8
                break
            if stop_when_idle and tick_summary:
                occ = int(tick_summary.get("occupied_before_tick") or 0)
                disp_new_now = len(tick_summary.get("dispatched_new_tasks") or [])
                disp_res_now = len(tick_summary.get("dispatched_resumes") or [])
                pend_now = int(tick_summary.get("pending_new_tasks_before_tick") or 0)
                res_avail = int(tick_summary.get("resume_queue_available") or 0)
                is_paused = bool(tick_summary.get("paused"))
                budget_done = max_new_tasks > 0 and dispatched_new_total >= max_new_tasks
                if is_paused and not budget_done and occ == 0 and disp_new_now == 0 and disp_res_now == 0 and res_avail == 0:
                    if not args.json:
                        print("[watch] 当前调度器已暂停（paused），有界后台任务未派发；如需启动请先执行 resume-dispatch。")
                    break
                work_exhausted = (budget_done or pend_now == 0) and res_avail == 0
                if occ == 0 and disp_new_now == 0 and disp_res_now == 0 and work_exhausted:
                    if not args.json:
                        print(f"[watch] 本批有界任务已全部跑完（共新派 {dispatched_new_total} 条），自动退出等待你人工验收。")
                    break
            if max_iters > 0 and iteration >= max_iters:
                break
            deadline = time.time() + interval
            while not stop_flag[0] and time.time() < deadline:
                time.sleep(min(0.5, max(0.05, deadline - time.time())))
    finally:
        _release_watch_lock(str(base_home))
    return exit_code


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

    ps = sub.add_parser("status", help="只读查看当前并发占槽、暂停状态、熔断器、短单回补状态与任务进度")
    ps.add_argument("--tasks", default=None, help="可选：同时统计该清单剩余待派发任务数")
    ps.add_argument("--hours", type=float, default=24.0, help="回补候选统计回溯小时数（默认 24）")
    ps.add_argument("--env-file", default=None, help="可选：安全加载 KEY=VALUE 密钥文件定位账号（不传也自动回退到最近活跃账号）")
    ps.add_argument("--short-rescue-window-min", type=float, default=DEFAULT_SHORT_RESCUE_WINDOW_MIN, help="短单回补窗口分钟数（默认 1440）")
    ps.add_argument("--no-under-floor-429-rescue", action="store_true", help="关闭对 <15 轮无缺工具且已过冷却的 429 断流单自动救回")
    ps.add_argument("--no-under-floor-missing-tool-trial", action="store_true", help="关闭对 <15 轮尾部缺工具中断单的最低优先级 1 次试救")
    ps.add_argument("--resume-cooldown-sec", type=float, default=DEFAULT_RESUME_COOLDOWN_SEC, help="回补冷却退避秒数（默认 180）")
    ps.add_argument("--finish-grace-sec", type=float, default=DEFAULT_FINISH_GRACE_SEC, help="刚结束结算宽限秒数（默认 60）")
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
        parser.add_argument("--interrupted-only", action="store_true", help="严格仅回补中途断流会话（关闭新鲜短会话自动救回）")
        parser.add_argument("--short-rescue-window-min", type=float, default=DEFAULT_SHORT_RESCUE_WINDOW_MIN, help="自动救回正常收尾且严格 < 15 轮可救短会话的回溯分钟数（默认 1440 分钟即 24 小时，0=关闭；绝不碰 >=15 轮已合格单，也不降级缺工具/429 保护与零进展熔断）")
        parser.add_argument("--no-under-floor-429-rescue", action="store_true", help="关闭对严格 <15 轮、无缺工具且已过冷却的 429 断流会话自动救回（默认开启，仍严格拦截 >=15 轮 429 会话和缺工具会话）")
        parser.add_argument("--no-under-floor-missing-tool-trial", action="store_true", help="关闭对严格 <15 轮尾部缺工具中断单的最低优先级 1 次安全试救（默认开启，>=15 轮缺工具仍严格拦截）")
        parser.add_argument("--resume-cooldown-sec", type=float, default=DEFAULT_RESUME_COOLDOWN_SEC, help="同一会话回补未达标后的冷却退避秒数（默认 180s，彻底杜绝 watch 每分钟反复空重派）")
        parser.add_argument("--finish-grace-sec", type=float, default=DEFAULT_FINISH_GRACE_SEC, help="正常收尾短会话刚结束后的结算宽限秒数（默认 60s，宽限期内不重复派回补）")
        parser.add_argument("--max-total-resumes-per-thread", type=int, default=DEFAULT_MAX_TOTAL_RESUMES_PER_THREAD, help="同一会话累计未达标回补总次数上限（默认 3；已闭合短单零进展 1 次即停、最多 2 次）")
        parser.add_argument("--include-closed-short", action="store_true", help="兼容开关：显式确保开启新鲜短会话救回（仍受窗口与缺工具/429 安全保护）")
        parser.add_argument("--only-under-target", action="store_true", help="仅回补低于 15 轮的候选")
        parser.add_argument("--min-user-turns", type=int, default=DEFAULT_MIN_USER_TURNS, help="本地用户回合下限（默认 1，不对已正常收尾会话强制追问凑轮）")
        parser.add_argument("--min-assistant-rounds", type=int, default=DEFAULT_MIN_ASSISTANT_ROUNDS, help="助手轮数基础下限（默认 15，严禁强制凑轮）")
        parser.add_argument("--no-enforce-min-rounds", action="store_true", help=argparse.SUPPRESS)
        parser.add_argument("--enforce-window-min", type=float, default=0.0, help=argparse.SUPPRESS)
        parser.add_argument("--active-grace-sec", type=int, default=300)
        parser.add_argument("--handoff-rounds", type=int, default=guard.DEFAULT_HANDOFF_ROUNDS)
        parser.add_argument("--handoff-tokens", type=int, default=guard.DEFAULT_HANDOFF_TOKENS)
        parser.add_argument("--skip-subagent", action="store_true")
        parser.add_argument("--codex-bin", default=None, help="codex 可执行文件路径")
        parser.add_argument("--model", default="", help="可选：为新任务全程锁定同一模型（如 gpt-6.3-astra，单会话全回合一致、绝不中途切模型）")
        parser.add_argument("--reasoning-effort", default="", choices=("", "low", "medium", "high", "xhigh", "max", "ultra"), help="可选：覆盖新任务的默认推理档位（默认建议保持 ultra 或沿用 config.toml）")
        parser.add_argument("--max-target-rounds", type=int, default=DEFAULT_MAX_TARGET_ROUNDS, help="多回合任务在续跑下一轮前的助手轮数软上限（默认 20，满足最少用户回合后 ≥20 轮即自然刹车跳过第 3 轮，避免逼近 80 轮封顶并提升周转）")
        parser.add_argument("--turn1-stop-rounds", type=int, default=DEFAULT_TURN1_STOP_ROUNDS, help="第 1 个用户回合完成后，若助手轮数严格超过该阈值（默认 30，即 ≥31 轮）则直接自然收尾、不再派发第 2 轮，防止续跑超出 80 轮封顶（0=关闭）")
        parser.add_argument("--min-session-turns", type=int, default=DEFAULT_MIN_SESSION_TURNS, help="多回合任务触发软上限早停前至少完成的用户回合数（默认 2，确保满足用户 ≥ 2 轮规则）")
        parser.add_argument("--timeout", type=int, default=1800, help="单任务总超时秒数（默认 1800s）")
        parser.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_SEC, help="流式假死无输出/无日志增长超时秒数（默认 420s=7分钟，超时即断开让下一轮自动续跑，0=关闭）")
        parser.add_argument("--stagger-sec", type=float, default=2.5, help="同批多路启动间隔基数秒（默认 2.5s）")
        parser.add_argument("--jitter", type=float, default=1.5, help="随机抖动秒数（默认 1.5s）")
        parser.add_argument("--max-task-retries", type=int, default=2, help="单条新任务失败后最多自动重试次数（默认 2）")
        parser.add_argument("--resume-prompt", default=DEFAULT_RESUME_PROMPT, help="断流中断续跑提示词（默认仅自然续接未完成工程工作，不含凑轮话术）")
        parser.add_argument("--short-followup-prompt", default=DEFAULT_SHORT_FOLLOWUP_PROMPT, help="新鲜 <15 轮正常收尾短会话的自然工程深化跟进提示词（不含中断字样或凑轮话术）")
        parser.add_argument("--raw-prompt", action="store_true", help=argparse.SUPPRESS)
        parser.add_argument("--no-full-access", action="store_true", help="不附加 --dangerously-bypass-approvals-and-sandbox")
        parser.add_argument("--allow-subagents", action="store_true", help="允许 Codex 内部调用 spawn_agent 派生子代理（默认强制禁用以防短线程拉低通过率）")
        parser.add_argument("--dry-run", action="store_true", help="只演练计算本轮派发队列，不真正启动任何进程")
        parser.add_argument("--json", action="store_true", help="输出结构化 JSON")

    pt = sub.add_parser("tick", help="执行一轮安全调度（回补优先，剩余槽位派发新任务，适合每 8~10 分钟巡检）")
    _add_tick_flags(pt)
    pt.set_defaults(func=cmd_tick)

    pw = sub.add_parser("watch", help="单实例常驻/有界后台调度（支持 --max-new-tasks + --stop-when-idle 人工验收停机，零 pkill）")
    _add_tick_flags(pw)
    pw.add_argument("--interval", type=float, default=60.0, help="巡检间隔秒数（默认 60s，空槽即补不空转）")
    pw.add_argument("--env-file", default=None, help="可选：每轮安全重载的 KEY=VALUE 密钥文件路径（绝不打印）")
    pw.add_argument("--max-iterations", type=int, default=0, help="可选：最多执行轮数（0=常驻运行）")
    pw.add_argument("--max-new-tasks", type=int, default=0, help="可选：本次运行最多新派发任务数（如设 1 或 2，用于单任务/小批次后台运行后人工验收；0=不限）")
    pw.add_argument("--stop-when-idle", action="store_true", help="有界模式：当已派任务全部跑完且达到 --max-new-tasks 或待派清空时自动退出，不无限空跑")
    pw.set_defaults(func=cmd_watch)

    # Internal detached workers (invoked by tick)
    pnw = sub.add_parser("_run-new-worker", help=argparse.SUPPRESS)
    pnw.add_argument("--worker-file", required=True)
    pnw.add_argument("--prompt-file", required=True)
    pnw.add_argument("--cwd", required=True)
    pnw.add_argument("--codex-bin", required=True)
    pnw.add_argument("--model", default="")
    pnw.add_argument("--reasoning-effort", default="")
    pnw.add_argument("--max-target-rounds", type=int, default=DEFAULT_MAX_TARGET_ROUNDS)
    pnw.add_argument("--turn1-stop-rounds", type=int, default=DEFAULT_TURN1_STOP_ROUNDS)
    pnw.add_argument("--min-session-turns", type=int, default=DEFAULT_MIN_SESSION_TURNS)
    pnw.add_argument("--timeout", type=int, default=1800)
    pnw.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_SEC)
    pnw.add_argument("--delay", type=float, default=0.0)
    pnw.add_argument("--no-full-access", action="store_true")
    pnw.add_argument("--allow-subagents", action="store_true")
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
    prw.add_argument("--model", default="")
    prw.add_argument("--reasoning-effort", default="")
    prw.add_argument("--verified-only", action="store_true")
    prw.add_argument("--interrupted-only", action="store_true")
    prw.add_argument("--allow-under-floor-429-rescue", action="store_true")
    prw.add_argument("--allow-under-floor-missing-tool-trial", action="store_true")
    prw.add_argument("--allow-fresh-short-min", type=float, default=0.0)
    prw.add_argument("--resume-cooldown-sec", type=float, default=0.0)
    prw.add_argument("--finish-grace-sec", type=float, default=0.0)
    prw.add_argument("--max-total-resumes-per-thread", type=int, default=DEFAULT_MAX_TOTAL_RESUMES_PER_THREAD)
    prw.add_argument("--only-under-target", action="store_true")
    prw.add_argument("--no-full-access", action="store_true")
    prw.add_argument("--allow-subagents", action="store_true")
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
