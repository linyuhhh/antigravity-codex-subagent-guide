#!/usr/bin/env python3
"""
tests/test_codex_relay_guard.py
全场景自动化测试：验证 codex_relay_guard.py 在 0.177.4/0.180+、20并发、RUNNING保护、
原子抢锁、防误新开、429 退避降速、403 全局硬熔断及密钥预警下的全部行为。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "codex_relay_guard.py"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import codex_relay_guard as guard  # noqa: E402


def _recent_stamp(age_sec: float = 600.0) -> str:
    return time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(time.time() - age_sec))


def write_jsonl(path: pathlib.Path, records: list[dict], age_sec: float = 600.0) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ts = time.time() - age_sec
    os.utime(path, (ts, ts))
    return path


def make_0180_session(
    tid: str,
    cwd: str,
    user_turns: int,
    assistant_rounds: int,
    unclosed: bool = False,
    missing_tool: bool = False,
    secret_text: str = "",
) -> list[dict]:
    recs: list[dict] = [{"type": "session_meta", "payload": {"id": tid, "cwd": cwd}}]
    for i in range(user_turns):
        recs.append({"type": "turn_context", "payload": {"turn": i}})
        recs.append({"type": "event_msg", "payload": {"type": "task_started"}})
        if i < user_turns - 1 or not unclosed:
            recs.append({"type": "event_msg", "payload": {"type": "task_complete"}})
    for r in range(assistant_rounds):
        recs.append({"type": "token_usage_record", "payload": {"total_tokens": (r + 1) * 100}})
        recs.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"c_{r}"}})
        if not (missing_tool and r == assistant_rounds - 1):
            recs.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"c_{r}"}})
    if not unclosed and not missing_tool:
        recs.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "done"}})
    if secret_text:
        recs.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": secret_text}})
    return recs


def make_0177_session(tid: str, cwd: str, user_turns: int, unique_rounds: int, duplicate_heartbeats: int = 3) -> list[dict]:
    """模拟 Codex CLI 0.177.4：无顶层 token_usage_record 和 turn_context，仅有 event_msg:user_message + 带心跳重复的 token_count。"""
    recs: list[dict] = [{"type": "session_meta", "payload": {"id": tid, "cwd": cwd}}]
    for _ in range(user_turns):
        recs.append({"type": "event_msg", "payload": {"type": "user_message"}})
        recs.append({"type": "event_msg", "payload": {"type": "task_started"}})
        recs.append({"type": "event_msg", "payload": {"type": "task_complete"}})
    recs.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "ok"}})
    for r in range(1, unique_rounds + 1):
        for _ in range(duplicate_heartbeats):
            recs.append(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"total_tokens": r * 500}},
                    },
                }
            )
    return recs


def run_cli(codex_home: pathlib.Path, *cli_args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), "--codex-home", str(codex_home), *cli_args]
    env = os.environ.copy()
    # 隔离宿主机当前真实在跑的 codex 进程，避免生产任务干扰隔离单元测试断言
    env["CODEX_GUARD_IGNORE_HOST_PROCS"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)


class TestCodexRelayGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name) / "codex_home"
        self.sessions = self.home / "sessions" / "2026" / "12" / "28"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.workdir = pathlib.Path(self._tmp.name) / "workspace"
        self.workdir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_mock_codex(self, mode: str, args_dump_file: pathlib.Path, target_rollout: pathlib.Path | None = None) -> pathlib.Path:
        """构造跨平台可执行 mock codex，用于真实跑通 resume 子进程流程。"""
        py_impl = pathlib.Path(self._tmp.name) / f"mock_codex_{mode}.py"
        py_impl.write_text(
            f"""import json, pathlib, sys
pathlib.Path({str(args_dump_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
mode = {mode!r}
if mode == "ok":
    target_str = {str(target_rollout) if target_rollout is not None else ""!r}
    if target_str:
        p = pathlib.Path(target_str)
        extra = [
            {{"type": "turn_context", "payload": {{"turn": 99}}}},
            {{"type": "event_msg", "payload": {{"type": "task_started"}}}},
        ] + [
            item
            for i in range(8)
            for item in (
                {{"type": "token_usage_record", "payload": {{"total_tokens": 9000 + i}}}},
                {{"type": "response_item", "payload": {{"type": "custom_tool_call", "call_id": f"mk_{{i}}"}}}},
                {{"type": "response_item", "payload": {{"type": "custom_tool_call_output", "call_id": f"mk_{{i}}"}}}},
            )
        ] + [
            {{"type": "response_item", "payload": {{"type": "message", "role": "assistant", "content": "resume done"}}}},
            {{"type": "event_msg", "payload": {{"type": "task_complete"}}}},
        ]
        with p.open("a", encoding="utf-8") as f:
            for r in extra:
                f.write(json.dumps(r) + "\\n")
    print("mock resume ok")
    sys.exit(0)
elif mode == "429":
    print("HTTP 429 Too Many Requests: rate_limit exceeded", file=sys.stderr)
    sys.exit(1)
elif mode == "403":
    print("HTTP 403 Forbidden: 账号已永久停用 API 调用", file=sys.stderr)
    sys.exit(1)
""",
            encoding="utf-8",
        )
        if os.name == "nt":
            shim = pathlib.Path(self._tmp.name) / f"mock_codex_{mode}.cmd"
            shim.write_text(f'@echo off\r\n"{sys.executable}" "{py_impl}" %*\r\n', encoding="utf-8")
            return shim
        shim = pathlib.Path(self._tmp.name) / f"mock_codex_{mode}.sh"
        shim.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_impl}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        return shim

    def test_0177_and_0180_round_counting(self) -> None:
        t180 = "11111111-1111-1111-1111-111111111111"
        t177_ok = "22222222-2222-2222-2222-222222222222"
        t177_short = "33333333-3333-3333-3333-333333333333"

        write_jsonl(self.sessions / f"rollout-{t180}.jsonl", make_0180_session(t180, str(self.workdir), 2, 16))
        write_jsonl(self.sessions / f"rollout-{t177_ok}.jsonl", make_0177_session(t177_ok, str(self.workdir), 2, 15, duplicate_heartbeats=4))
        write_jsonl(self.sessions / f"rollout-{t177_short}.jsonl", make_0177_session(t177_short, str(self.workdir), 3, 9, duplicate_heartbeats=4))

        r1 = run_cli(self.home, "check", t180, "--json")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual((d1["user_turns"], d1["assistant_rounds"], d1["round_source"]), (2, 16, "token_usage_record"))

        r2 = run_cli(self.home, "check", t177_ok, "--json")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertEqual((d2["user_turns"], d2["assistant_rounds"], d2["round_source"]), (2, 15, "event_msg:token_count"))

        # 0.177.4 token_count 带 info:null 空心跳绝不能虚增轮数（12 轮 + 6 条 info:null 仍必须是 12 轮 NEED_RESUME）
        t177_null = "34343434-3434-3434-3434-343434343434"
        null_recs = make_0177_session(t177_null, str(self.workdir), 5, 12, duplicate_heartbeats=2)
        for _ in range(6):
            null_recs.append({"type": "event_msg", "payload": {"type": "token_count", "info": None, "rate_limits": {"remaining": 10}}})
        write_jsonl(self.sessions / f"rollout-{t177_null}.jsonl", null_recs)
        r_null = run_cli(self.home, "check", t177_null, "--json")
        self.assertEqual(r_null.returncode, 2)
        d_null = json.loads(r_null.stdout)
        self.assertEqual((d_null["status"], d_null["assistant_rounds"]), ("NEED_RESUME", 12))

        r3 = run_cli(self.home, "check", t177_short, "--json")
        self.assertEqual(r3.returncode, 2)
        d3 = json.loads(r3.stdout)
        self.assertEqual((d3["status"], d3["assistant_rounds"]), ("NEED_RESUME", 9))

    def test_interrupted_missing_tools_and_secret_taint(self) -> None:
        t_intr = "44444444-4444-4444-4444-444444444444"
        t_miss = "55555555-5555-5555-5555-555555555555"
        t_sec = "66666666-6666-6666-6666-666666666666"
        t_arg_sec = "67676767-6767-6767-6767-676767676767"
        # 运行时动态拼接测试样本，保证测试文件源码本身不含任何连续密钥字面量
        fake_secret = "sk" + "-" + "demo" + "0" * 24
        fake_jwt = ".".join(["eyJ" + "a" * 12, "eyJ" + "b" * 12, "c" * 14])

        write_jsonl(self.sessions / f"rollout-{t_intr}.jsonl", make_0180_session(t_intr, str(self.workdir), 2, 11, unclosed=True), age_sec=900)
        write_jsonl(self.sessions / f"rollout-{t_miss}.jsonl", make_0180_session(t_miss, str(self.workdir), 2, 12, unclosed=True, missing_tool=True), age_sec=900)
        write_jsonl(self.sessions / f"rollout-{t_sec}.jsonl", make_0180_session(t_sec, str(self.workdir), 2, 18, secret_text=f"sample={fake_secret}"), age_sec=900)
        # 模拟旧会话里工具调用入参（写代码/写示例）包含假 JWT 示例凭据，也必须在 resume 前被提前拦住
        arg_recs = make_0180_session(t_arg_sec, str(self.workdir), 2, 10)
        arg_recs.append({"type": "response_item", "payload": {"type": "function_call", "call_id": "c_jwt", "arguments": json.dumps({"example": fake_jwt})}})
        arg_recs.append({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c_jwt", "output": "ok"}})
        arg_recs.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "done"}})
        write_jsonl(self.sessions / f"rollout-{t_arg_sec}.jsonl", arg_recs, age_sec=900)

        r_intr = run_cli(self.home, "check", t_intr, "--json")
        self.assertEqual(r_intr.returncode, 2)
        d_intr = json.loads(r_intr.stdout)
        self.assertEqual(d_intr["status"], "INTERRUPTED_RESUMABLE")
        self.assertTrue(d_intr["interrupted"])
        self.assertEqual(d_intr["missing_tool_count"], 0)

        r_miss = run_cli(self.home, "check", t_miss, "--json")
        self.assertEqual(r_miss.returncode, 2)
        d_miss = json.loads(r_miss.stdout)
        self.assertEqual(d_miss["status"], "INTERRUPTED_RESUMABLE")
        self.assertEqual(d_miss["missing_tool_count"], 1)

        r_sec = run_cli(self.home, "check", t_sec, "--json")
        self.assertEqual(r_sec.returncode, 3)
        d_sec = json.loads(r_sec.stdout)
        self.assertEqual(d_sec["status"], "SECRET_TAINTED")
        self.assertNotIn(fake_secret, r_sec.stdout + r_sec.stderr)

        # resume 必须拒绝染毒会话（含输出泄密与工具入参示例凭据）
        r_res = run_cli(self.home, "resume", t_sec, "--prompt", "test")
        self.assertEqual(r_res.returncode, 3)

        r_arg_chk = run_cli(self.home, "check", t_arg_sec, "--json")
        self.assertEqual(r_arg_chk.returncode, 3)
        self.assertEqual(json.loads(r_arg_chk.stdout)["status"], "SECRET_TAINTED")
        self.assertNotIn(fake_jwt, r_arg_chk.stdout + r_arg_chk.stderr)
        self.assertEqual(run_cli(self.home, "resume", t_arg_sec, "--prompt", "test").returncode, 3)

    def test_running_protection_and_20_way_atomic_lock_race(self) -> None:
        t_run = "77777777-7777-7777-7777-777777777777"
        write_jsonl(self.sessions / f"rollout-{t_run}.jsonl", make_0180_session(t_run, str(self.workdir), 1, 6, unclosed=True), age_sec=600)

        # 1) 20 路并发争抢同一个 thread_id 的原子锁，只能有严格 1 路成功
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
            futs = [ex.submit(guard.acquire_thread_lock, str(self.home), t_run) for _ in range(20)]
            results = [f.result() for f in futs]
        winners = [ok for ok, _ in results if ok]
        self.assertEqual(len(winners), 1, f"Expected exactly 1 lock winner, got {len(winners)}")

        # 2) 锁存活期间 check 与 resume 必须返回退出码 6 (RUNNING)
        r_chk = run_cli(self.home, "check", t_run, "--json")
        self.assertEqual(r_chk.returncode, 6)
        self.assertEqual(json.loads(r_chk.stdout)["status"], "RUNNING")

        r_res = run_cli(self.home, "resume", t_run, "--prompt", "should abort")
        self.assertEqual(r_res.returncode, 6)

        # 3) 释放锁并模拟僵尸锁（已死 PID 99999999），验证自动清理恢复可回补
        guard.release_thread_lock(str(self.home), t_run)
        lp = guard.lock_path(str(self.home), t_run)
        lp.write_text(json.dumps({"thread_id": t_run, "pid": 99999999, "started_at": time.time() - 999}), encoding="utf-8")

        r_chk2 = run_cli(self.home, "check", t_run, "--json")
        self.assertEqual(r_chk2.returncode, 2)
        self.assertEqual(json.loads(r_chk2.stdout)["status"], "INTERRUPTED_RESUMABLE")
        self.assertFalse(lp.exists())

    def test_20_concurrency_plan_slots_and_priority(self) -> None:
        # 构造：4个RUNNING(活锁) + 3个NEED_RESUME(分别12/8/4轮) + 2个INTERRUPTED + 1个SECRET_TAINTED + 2个OK
        for i in range(4):
            tid = f"aaaa000{i}-0000-0000-0000-000000000000"
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 1, 5, unclosed=True), age_sec=600)
            ok, _ = guard.acquire_thread_lock(str(self.home), tid)
            self.assertTrue(ok)

        for idx, rnd in enumerate([4, 12, 8]):
            tid = f"bbbb000{idx}-0000-0000-0000-000000000000"
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 2, rnd), age_sec=600)

        t_intr0 = "cccc0000-0000-0000-0000-000000000000"
        t_intr1 = "cccc0001-0000-0000-0000-000000000000"
        write_jsonl(self.sessions / f"rollout-{t_intr0}.jsonl", make_0180_session(t_intr0, str(self.workdir), 2, 10, unclosed=True, missing_tool=False), age_sec=600)
        write_jsonl(self.sessions / f"rollout-{t_intr1}.jsonl", make_0180_session(t_intr1, str(self.workdir), 2, 11, unclosed=True, missing_tool=True), age_sec=600)

        t_sec = "dddd0000-0000-0000-0000-000000000000"
        fake_gh = "ghp" + "_" + "x" * 24
        write_jsonl(self.sessions / f"rollout-{t_sec}.jsonl", make_0180_session(t_sec, str(self.workdir), 2, 6, secret_text=fake_gh), age_sec=600)

        t_ok = "eeee0000-0000-0000-0000-000000000000"
        write_jsonl(self.sessions / f"rollout-{t_ok}.jsonl", make_0180_session(t_ok, str(self.workdir), 2, 20), age_sec=600)

        res = run_cli(self.home, "--max-concurrency", "20", "plan", "--hours", "24", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        plan = json.loads(res.stdout)

        self.assertEqual(plan["active_slots"], 4)
        self.assertEqual(plan["free_slots"], 16)
        q = plan["dispatch_resume_queue"]
        self.assertEqual(len(q), 5)
        # 顺序：先无缺工具 INTERRUPTED（站方不豁免，最紧急）-> NEED_RESUME 按轮数倒序(12 -> 8 -> 4) -> 缺工具 INTERRUPTED
        self.assertEqual([x["thread_id"] for x in q], [
            t_intr0,
            "bbbb0001-0000-0000-0000-000000000000",
            "bbbb0002-0000-0000-0000-000000000000",
            "bbbb0000-0000-0000-0000-000000000000",
            t_intr1,
        ])
        self.assertEqual(plan["allow_new_session_slots"], 11)
        self.assertEqual(plan["active_slots"] + len(q) + plan["allow_new_session_slots"], 20)

    def test_resume_0177_arg_order_prevent_new_and_429_403_breaker(self) -> None:
        # 1) 不存在的 thread_id 必须返回 4 拒绝执行（防误新开）
        r_missing = run_cli(self.home, "resume", "99999999-9999-9999-9999-999999999999", "--prompt", "no new")
        self.assertEqual(r_missing.returncode, 4)

        tid = "88888888-8888-8888-8888-888888888888"
        rollout = write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 1, 9), age_sec=600)
        args_dump = pathlib.Path(self._tmp.name) / "captured_args.json"

        # 2) mock 429：触发全局冷却 + AIMD 并发 20 -> 10，后续 plan 被 7 拦截
        mock_429 = self._create_mock_codex("429", args_dump)
        r_429 = run_cli(self.home, "--max-concurrency", "20", "resume", tid, "--codex-bin", str(mock_429), "--jitter", "0", "--prompt", "try 429")
        self.assertEqual(r_429.returncode, 7, r_429.stdout + r_429.stderr)
        captured = json.loads(args_dump.read_text(encoding="utf-8"))
        # 严格校验 0.177.4/0.180 参数顺序：exec -> -C -> cwd -> --skip-git-repo-check -> -c multi_agent=false -> --dangerously... -> resume -> tid -> prompt
        self.assertEqual(
            captured[:10],
            [
                "exec",
                "-C",
                str(self.workdir),
                "--skip-git-repo-check",
                "-c",
                "features.multi_agent=false",
                "-c",
                "features.multi_agent_v2=false",
                "--dangerously-bypass-approvals-and-sandbox",
                "resume",
            ],
        )
        self.assertEqual(captured[10], tid)

        r_plan_429 = run_cli(self.home, "--max-concurrency", "20", "plan", "--json")
        self.assertEqual(r_plan_429.returncode, 7)
        p429 = json.loads(r_plan_429.stdout)
        self.assertEqual(p429["breaker"]["state"], "COOLDOWN_429")
        self.assertEqual(p429["effective_max_concurrency"], 10)
        self.assertEqual(p429["free_slots"], 0)
        self.assertEqual(p429["allow_new_session_slots"], 0)

        # 3) 模拟冷却期到期后成功恢复 1 次：resume 跑完自动复核变 OK(0)，且 AIMD 缓慢 10 -> 11
        st = guard.load_breaker(str(self.home), 20)
        st["cooldown_until"] = time.time() - 5
        guard.save_breaker(str(self.home), st)

        mock_ok = self._create_mock_codex("ok", args_dump, target_rollout=rollout)
        r_ok = run_cli(self.home, "--max-concurrency", "20", "resume", tid, "--codex-bin", str(mock_ok), "--jitter", "0", "--prompt", "finish tests")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertFalse(guard.lock_path(str(self.home), tid).exists())
        st_after_ok = guard.load_breaker(str(self.home), 20)
        self.assertEqual(st_after_ok["state"], "OPEN")
        self.assertEqual(st_after_ok["recommended_max_concurrency"], 11)

        # 4) mock 403：立刻触发全局硬停机 HALT_403(8)，plan 与后续 resume 全部拒绝，直到人工 --reset
        tid2 = "abababab-abab-abab-abab-abababababab"
        write_jsonl(self.sessions / f"rollout-{tid2}.jsonl", make_0180_session(tid2, str(self.workdir), 1, 7), age_sec=600)
        mock_403 = self._create_mock_codex("403", args_dump)
        r_403 = run_cli(self.home, "--max-concurrency", "20", "resume", tid2, "--codex-bin", str(mock_403), "--jitter", "0", "--prompt", "hit 403")
        self.assertEqual(r_403.returncode, 8)

        r_plan_403 = run_cli(self.home, "--max-concurrency", "20", "plan", "--json")
        self.assertEqual(r_plan_403.returncode, 8)
        self.assertEqual(json.loads(r_plan_403.stdout)["breaker"]["state"], "HALT_403")

        r_blocked = run_cli(self.home, "resume", tid2, "--prompt", "blocked")
        self.assertEqual(r_blocked.returncode, 8)

        # 5) 人工 reset 后恢复 OPEN(0) 且并发回到 20
        r_rst = run_cli(self.home, "--max-concurrency", "20", "breaker", "--reset")
        self.assertEqual(r_rst.returncode, 0)
        self.assertEqual(json.loads(r_rst.stdout)["recommended_max_concurrency"], 20)

    def test_multiprocess_concurrent_resume_mutual_exclusion(self) -> None:
        """真实多进程并发：4 个外部进程同时对同一 thread_id 执行 resume，严格仅 1 个执行成功(0)，其余 3 个被 RUNNING 硬拦截(6)。"""
        tid = "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd"
        rollout = write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 1, 10), age_sec=600)
        py_slow = pathlib.Path(self._tmp.name) / "mock_codex_slow.py"
        py_slow.write_text(
            f"""import json, pathlib, sys, time
time.sleep(1.5)
p = pathlib.Path({str(rollout)!r})
extra = [
    {{"type": "turn_context", "payload": {{"turn": 2}}}},
    {{"type": "event_msg", "payload": {{"type": "task_started"}}}},
] + [
    item
    for i in range(6)
    for item in (
        {{"type": "token_usage_record", "payload": {{"total_tokens": 5000 + i}}}},
        {{"type": "response_item", "payload": {{"type": "custom_tool_call", "call_id": f"sl_{{i}}"}}}},
        {{"type": "response_item", "payload": {{"type": "custom_tool_call_output", "call_id": f"sl_{{i}}"}}}},
    )
] + [
    {{"type": "response_item", "payload": {{"type": "message", "role": "assistant", "content": "slow done"}}}},
    {{"type": "event_msg", "payload": {{"type": "task_complete"}}}},
]
with p.open("a", encoding="utf-8") as f:
    for r in extra:
        f.write(json.dumps(r) + "\\n")
print("slow ok")
""",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_slow = pathlib.Path(self._tmp.name) / "mock_codex_slow.cmd"
            mock_slow.write_text(f'@echo off\r\n"{sys.executable}" "{py_slow}" %*\r\n', encoding="utf-8")
        else:
            mock_slow = pathlib.Path(self._tmp.name) / "mock_codex_slow.sh"
            mock_slow.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_slow}" "$@"\n', encoding="utf-8")
            mock_slow.chmod(0o755)

        def invoke_resume() -> int:
            r = run_cli(
                self.home,
                "--max-concurrency", "20",
                "resume", tid,
                "--codex-bin", str(mock_slow),
                "--jitter", "0",
                "--prompt", "concurrent test",
            )
            return r.returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(invoke_resume) for _ in range(4)]
            codes = sorted(f.result() for f in futs)

        self.assertEqual(codes.count(0), 1, f"Expected 1 winner(0) and 3 blocked(6), got {codes}")
        self.assertEqual(codes.count(6), 3, f"Expected 1 winner(0) and 3 blocked(6), got {codes}")
        self.assertFalse(guard.lock_path(str(self.home), tid).exists())

    def test_cloud_reboot_boot_id_recovery_and_unrecoverable_blacklist(self) -> None:
        """模拟 Muse 云端电脑重启：PID 被复用 + 文件仅10秒前写入 -> boot_id 变化自动清锁并冷启动恢复 + 断裂历史自动进 UNRECOVERABLE 黑名单。"""
        t_clean = "f1f1f1f1-1111-1111-1111-111111111111"
        t_broken = "f2f2f2f2-2222-2222-2222-222222222222"

        # 重启前仅 10 秒前写入，且两条都处于未闭合状态
        write_jsonl(self.sessions / f"rollout-{t_clean}.jsonl", make_0180_session(t_clean, str(self.workdir), 2, 11, unclosed=True, missing_tool=False), age_sec=10)
        write_jsonl(self.sessions / f"rollout-{t_broken}.jsonl", make_0180_session(t_broken, str(self.workdir), 2, 9, unclosed=True, missing_tool=True), age_sec=10)

        # 故意把旧锁的 PID 写成当前存活的 os.getpid()，但 boot_id 为旧启动周期 -> 模拟最阴险的云端重启 PID 复用
        for tid in (t_clean, t_broken):
            lp = guard.lock_path(str(self.home), tid)
            lp.write_text(
                json.dumps({"thread_id": tid, "pid": os.getpid(), "boot_id": "cloud-boot-OLD-001", "started_at": time.time() - 20}),
                encoding="utf-8",
            )

        # 云端重启后（新 boot_id）：执行 recover
        r_rec = run_cli(
            self.home,
            "--max-concurrency", "20",
            "recover", "--hours", "24", "--reboot-warmup-concurrency", "5", "--json",
            extra_env={"CODEX_GUARD_BOOT_ID": "cloud-boot-NEW-002"},
        )
        self.assertEqual(r_rec.returncode, 0, r_rec.stdout + r_rec.stderr)
        rec = json.loads(r_rec.stdout)
        self.assertEqual(rec["purged_stale_locks"], 2)
        self.assertEqual(rec["active_slots"], 0)
        self.assertEqual(rec["effective_max_concurrency"], 5)
        self.assertEqual([x["thread_id"] for x in rec["dispatch_resume_queue"]], [t_clean, t_broken])

        # 模拟对 t_broken 试救时，中转站拒收断裂工具历史
        py_broken = pathlib.Path(self._tmp.name) / "mock_codex_broken.py"
        py_broken.write_text('import sys\nprint("HTTP 400: No tool output found for function call c_8", file=sys.stderr)\nsys.exit(1)\n', encoding="utf-8")
        if os.name == "nt":
            mock_broken = pathlib.Path(self._tmp.name) / "mock_codex_broken.cmd"
            mock_broken.write_text(f'@echo off\r\n"{sys.executable}" "{py_broken}" %*\r\n', encoding="utf-8")
        else:
            mock_broken = pathlib.Path(self._tmp.name) / "mock_codex_broken.sh"
            mock_broken.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_broken}" "$@"\n', encoding="utf-8")
            mock_broken.chmod(0o755)

        r_try = run_cli(
            self.home,
            "resume", t_broken,
            "--after-reboot", "--codex-bin", str(mock_broken), "--jitter", "0", "--prompt", "try rescue",
            extra_env={"CODEX_GUARD_BOOT_ID": "cloud-boot-NEW-002"},
        )
        self.assertEqual(r_try.returncode, 3, r_try.stdout + r_try.stderr)

        # 再次 recover/plan 时，t_broken 已自动标为 UNRECOVERABLE 跳过，绝不死循环
        r_rec2 = run_cli(
            self.home,
            "--max-concurrency", "20",
            "recover", "--hours", "24", "--json",
            extra_env={"CODEX_GUARD_BOOT_ID": "cloud-boot-NEW-002"},
        )
        self.assertEqual(r_rec2.returncode, 0)
        rec2 = json.loads(r_rec2.stdout)
        self.assertEqual(rec2["skipped_unrecoverable_count"], 1)
        self.assertEqual([x["thread_id"] for x in rec2["dispatch_resume_queue"]], [t_clean])

    def test_copied_old_rollout_skipped_by_filename_date(self) -> None:
        """模拟合并旧目录时 cp 刷掉了 mtime：3 天前的 rollout 文件即使 mtime 是刚刚，也必须被文件名时间戳自动过滤，防止误回补陈年老会话。"""
        t_old = "a1a1a1a1-1111-1111-1111-111111111111"
        t_now = "a2a2a2a2-2222-2222-2222-222222222222"
        old_name = time.strftime("rollout-%Y-%m-%dT%H-%M-%S", time.localtime(time.time() - 5 * 86400)) + f"-{t_old}.jsonl"
        now_name = time.strftime("rollout-%Y-%m-%dT%H-%M-%S", time.localtime(time.time() - 1200)) + f"-{t_now}.jsonl"

        # 两个文件 mtime 都是 10 分钟前（模拟刚被 cp 合并），但 old_name 实际是 5 天前创建的
        write_jsonl(self.sessions / old_name, make_0180_session(t_old, str(self.workdir), 2, 7), age_sec=600)
        write_jsonl(self.sessions / now_name, make_0180_session(t_now, str(self.workdir), 2, 8), age_sec=600)

        r_plan = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "24", "--json")
        self.assertEqual(r_plan.returncode, 0, r_plan.stdout + r_plan.stderr)
        q_ids = [x["thread_id"] for x in json.loads(r_plan.stdout)["dispatch_resume_queue"]]
        self.assertEqual(q_ids, [t_now], f"Expired copied rollout should be skipped, got {q_ids}")

    def test_window_selects_threads_and_compares_outside_copies(self) -> None:
        conflict = "80000000-0000-4000-8000-111111111111"
        resolved = "80000000-0000-4000-8000-222222222222"
        expired = "80000000-0000-4000-8000-333333333333"
        for tid, old, broken in [(conflict, True, False), (conflict, False, True),
                                 (resolved, True, True), (resolved, False, False), (expired, True, True)]:
            part = "old" if old else "new"
            data = make_0180_session(tid, str(self.workdir), 2, 3 if broken else 24,
                                     unclosed=broken, missing_tool=broken)
            write_jsonl(self.sessions / f"rollout-{part}-{tid}.jsonl", data, age_sec=91000 if old else 7200)
        audit = run_cli(self.home, "plan", "--hours", "24", "--audit-summary")
        self.assertEqual(audit.returncode, 0, audit.stderr)
        data = json.loads(audit.stdout)
        self.assertEqual(data["scanned_total_sessions"], 2)
        self.assertEqual(data["outside_window_copies"], 2)
        self.assertEqual(data["window_tail_counts"], {"missing_tool_output": 1})
        self.assertEqual(data["tail_counts"], {"copy_conflict": 1})
        self.assertEqual(data["copy_changes"][0]["window"]["missing"], 1)
        self.assertEqual(data["copy_changes"][0]["merged"]["status"], "REVIEW_REQUIRED")
        self.assertNotIn(conflict, audit.stdout)
        self.assertNotIn(str(self.workdir), audit.stdout)
        self.assertEqual(data["dispatch_batch_size"], 0)
        self.assertFalse(guard.scan_cache_path(str(self.home)).exists())
        for action in ("plan", "recover"):
            result = json.loads(run_cli(self.home, action, "--hours", "24", "--json").stdout)
            self.assertEqual(result["breakdown_by_status"], {"REVIEW_REQUIRED": 1, "OK": 1})
            self.assertEqual(result["dispatch_resume_queue"], [])
        scan = json.loads(run_cli(self.home, "scan", "--hours", "24", "--json").stdout)
        self.assertEqual({r["thread_id"]: r["status"] for r in scan["records"]},
                         {conflict: "REVIEW_REQUIRED", resolved: "OK"})
        check = json.loads(run_cli(self.home, "check", conflict, "--json").stdout)
        self.assertEqual((check["status"], check["duplicate_files"]), ("REVIEW_REQUIRED", 2))
        self.assertEqual(run_cli(self.home, "check", conflict[:12], "--json").returncode, 4)
        self.assertEqual(run_cli(self.home, "resume", conflict, "--prompt", "review",
                                 "--codex-bin", "must-not-run").returncode, 10)

    def test_short_finished_copy_requires_both_history_and_clean_end(self) -> None:
        names = ["finished", "aborted", "rate_limit", "no_history", "no_message", "same_time", "later_success"]
        ids = {name: f"8200000{i}-0000-4000-8000-111111111111" for i, name in enumerate(names)}
        for name, tid in ids.items():
            if name != "no_history":
                old = make_0180_session(tid, str(self.workdir), 2, 28, unclosed=name == "later_success")
                write_jsonl(self.sessions / f"rollout-old-{tid}.jsonl", old, age_sec=2400)
            rec = make_0180_session(tid, str(self.workdir), 1, 18 if name == "later_success" else 2, unclosed=True)
            if name == "aborted":
                event = {"type": "turn_aborted"}
            elif name == "rate_limit":
                event = {"type": "task_complete", "error": "HTTP 429 Too Many Requests"}
            elif name == "no_message":
                event = {"type": "task_complete"}
            else:
                event = {"type": "task_complete", "last_agent_message": "done"}
            rec.append({"type": "event_msg", "payload": event})
            latest = write_jsonl(self.sessions / f"rollout-latest-{tid}.jsonl", rec, age_sec=900)
            if name == "same_time":
                tied = make_0180_session(tid, str(self.workdir), 2, 6, unclosed=True, missing_tool=True)
                extra = write_jsonl(self.sessions / f"rollout-tied-{tid}.jsonl", tied)
                stamp = latest.stat().st_mtime_ns
                os.utime(extra, ns=(stamp, stamp))
        r = run_cli(self.home, "plan", "--hours", "0", "--audit-summary", "--only-under-target", "--interrupted-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["closed_copy_count"], 1)
        self.assertEqual(data["copy_conflict_counts"], {"aborted": 1, "rate_limit": 1, "unresolved": 1, "open": 1})
        self.assertEqual(data["breakdown_by_status"], {"OK": 2, "REVIEW_REQUIRED": 4, "NEED_RESUME": 1})
        self.assertEqual(data["eligible_resume_count"], 0)
        checked = json.loads(run_cli(self.home, "check", ids["finished"], "--json").stdout)
        self.assertEqual((checked["status"], checked["assistant_rounds"], checked["latest_copy_rounds"]), ("OK", 28, 2))
        self.assertTrue(checked["closed_copy_resolved"])
        skipped = run_cli(self.home, "resume", ids["finished"], "--codex-bin", "must-not-run", "--prompt", "review")
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertIn("SKIP [OK]", skipped.stdout + skipped.stderr)

    def test_audit_summary_is_uncached_and_never_dispatches(self) -> None:
        tid = "80000000-0000-4000-8000-444444444444"
        path = self.sessions / f"rollout-{tid}.jsonl"
        write_jsonl(path, make_0180_session(tid, str(self.workdir), 2, 7, unclosed=True))
        args = ("plan", "--hours", "24", "--interrupted-only", "--only-under-target")
        regular = json.loads(run_cli(self.home, *args, "--json").stdout)
        self.assertEqual(regular["dispatch_batch_size"], 1)
        audit = json.loads(run_cli(self.home, *args, "--audit-summary").stdout)
        self.assertEqual((audit["eligible_resume_count"], audit["dispatch_batch_size"]), (1, 0))
        self.assertTrue(audit["tail_report"][0]["open"])
        self.assertEqual(audit["tail_report"][0]["missing"], 0)

    def test_incremental_cache_speed_and_invalidation(self) -> None:
        """300 个含超大 world_state 行的会话文件：首次冷扫快、二次命中增量缓存极快，且文件追加后精准失效重算。"""
        big_ws = {"type": "world_state", "payload": {"blob": "x" * 20000}}
        target_tid = "b0000000-0000-0000-0000-000000000000"
        target_path = None
        for i in range(300):
            tid = f"b{i:07d}-0000-0000-0000-000000000000"
            rnd = 8 if i == 0 else 18
            recs = make_0180_session(tid, str(self.workdir), 2, rnd)
            recs.insert(1, big_ws)
            p = write_jsonl(self.sessions / f"rollout-{tid}.jsonl", recs, age_sec=600)
            if i == 0:
                target_path = p

        t0 = time.perf_counter()
        r1 = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "24", "--json")
        cold_s = time.perf_counter() - t0
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual([x["thread_id"] for x in json.loads(r1.stdout)["dispatch_resume_queue"]], [target_tid])

        t1 = time.perf_counter()
        r2 = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "24", "--json")
        warm_s = time.perf_counter() - t1
        self.assertEqual(r2.returncode, 0)
        self.assertLess(warm_s, 1.5, f"Warm cached 300-file plan too slow: {warm_s:.3f}s (cold={cold_s:.3f}s)")

        # 往 target_path 追加 8 轮使其达标(16 轮)，验证缓存自动失效并移出回补队列
        assert target_path is not None
        with target_path.open("a", encoding="utf-8") as f:
            for k in range(8):
                f.write(json.dumps({"type": "token_usage_record", "payload": {"total_tokens": 9000 + k}}) + "\n")
                f.write(json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"ap_{k}"}}) + "\n")
                f.write(json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"ap_{k}"}}) + "\n")
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "finished"}}) + "\n")
        r3 = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "24", "--json")
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(json.loads(r3.stdout)["dispatch_resume_queue"], [])

    def test_incomplete_tail_detection_and_all_history_plan(self) -> None:
        """验证：已满20轮且有task_complete，但最后停在 reasoning/tool_output/turn_aborted(无收尾assistant回复)的假闭合会话必须标为 INTERRUPTED_RESUMABLE；且 --hours 0 能全量捞出历史并准确报出 total_resumable_candidates。"""
        t_cut = "e1e1e1e1-1111-1111-1111-111111111111"
        t_old_short = "e2e2e2e2-2222-2222-2222-222222222222"

        # 构造一条 20 轮、task_started==task_complete，但末尾停在 reasoning 的“回复中途结束”假闭合会话
        cut_recs = make_0180_session(t_cut, str(self.workdir), 2, 20)
        cut_recs.append({"type": "response_item", "payload": {"type": "reasoning", "summary": "halfway thinking..."}})
        cut_recs.append({"type": "event_msg", "payload": {"type": "task_complete"}})
        write_jsonl(self.sessions / f"rollout-{t_cut}.jsonl", cut_recs, age_sec=600)

        # 构造一条 0.177.4 正常结束的会话：response_item 停在 tool_output，但紧接着有 event_msg:agent_message + task_complete(last_agent_message) -> 必须是 OK 绝不误杀！
        t_0177_ok = "e3e3e3e3-3333-3333-3333-333333333333"
        ok177_recs = make_0180_session(t_0177_ok, str(self.workdir), 2, 18, unclosed=False)
        ok177_recs.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c_tail"}})
        ok177_recs.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c_tail"}})
        ok177_recs.append({"type": "event_msg", "payload": {"type": "agent_message", "message": "all done"}})
        ok177_recs.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "all done"}})
        write_jsonl(self.sessions / f"rollout-{t_0177_ok}.jsonl", ok177_recs, age_sec=600)

        # 构造一条 task_complete 带 error 字段的失败假闭合会话 -> 必须标为 INTERRUPTED_RESUMABLE
        t_err_tc = "e4e4e4e4-4444-4444-4444-444444444444"
        err_recs = make_0180_session(t_err_tc, str(self.workdir), 2, 18)
        err_recs.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "stream disconnected"}}})
        write_jsonl(self.sessions / f"rollout-{t_err_tc}.jsonl", err_recs, age_sec=600)

        # 构造一条 3 天前未满 15 轮的历史会话
        old_name = time.strftime("rollout-%Y-%m-%dT%H-%M-%S", time.localtime(time.time() - 3 * 86400)) + f"-{t_old_short}.jsonl"
        write_jsonl(self.sessions / old_name, make_0180_session(t_old_short, str(self.workdir), 2, 10), age_sec=3 * 86400)

        self.assertEqual(run_cli(self.home, "check", t_0177_ok, "--json").returncode, 0)
        self.assertEqual(run_cli(self.home, "check", t_err_tc, "--json").returncode, 2)

        r_chk = run_cli(self.home, "check", t_cut, "--json")
        self.assertEqual(r_chk.returncode, 2, r_chk.stdout + r_chk.stderr)
        d_chk = json.loads(r_chk.stdout)
        self.assertEqual(d_chk["status"], "INTERRUPTED_RESUMABLE")
        self.assertTrue(d_chk["interrupted"])

        # --hours 0 全量扫描应捞出 t_cut、t_err_tc 和 3 天前的 t_old_short(共3条)，t_0177_ok 必须是 OK
        r_plan = run_cli(self.home, "--max-concurrency", "1", "plan", "--hours", "0", "--json")
        self.assertEqual(r_plan.returncode, 0)
        p = json.loads(r_plan.stdout)
        self.assertEqual(p["total_resumable_candidates"], 3)
        self.assertEqual(p["dispatch_batch_size"], 1)
        self.assertEqual(p["deferred_resume_count"], 2)
        self.assertEqual(p["breakdown_by_status"]["OK"], 1)
        self.assertEqual(p["breakdown_by_status"]["NEED_RESUME"], 1)
        self.assertEqual(p["breakdown_by_status"]["INTERRUPTED_RESUMABLE"], 2)

    def test_missing_env_key_preflight_and_nonzero_exit_never_ok(self) -> None:
        """验证：config.toml 配了 env_key 但环境缺失时直接退出码 9 拦截；codex 进程 exit=1 绝不误报 0(OK)。"""
        tid = "f9f9f9f9-9999-9999-9999-999999999999"
        write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 2, 10), age_sec=600)
        (self.home / "config.toml").write_text('model_provider = "custom"\n[model_providers.custom]\nenv_key = "MY_RELAY_TEST_ENV_KEY"\n', encoding="utf-8")

        # 1) 缺环境变量时在启动 codex 前直接拦截返回 9
        r_miss = run_cli(self.home, "resume", tid, "--codex-bin", sys.executable, "--jitter", "0", "--prompt", "hi")
        self.assertEqual(r_miss.returncode, 9, r_miss.stdout + r_miss.stderr)
        self.assertIn("MY_RELAY_TEST_ENV_KEY", r_miss.stderr)

        # 2) 已达标(OK)会话默认被 resume 硬门禁拦截直接跳过(返回 0 且绝不启动 codex)；仅加 --force 时才允许强行续跑，且若 codex exit=1 绝不误报 0(OK)
        tid_ok = "fafafafa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        write_jsonl(self.sessions / f"rollout-{tid_ok}.jsonl", make_0180_session(tid_ok, str(self.workdir), 2, 18), age_sec=600)
        py_fail = pathlib.Path(self._tmp.name) / "mock_codex_fail1.py"
        py_fail.write_text('import sys\nprint("generic failure", file=sys.stderr)\nsys.exit(1)\n', encoding="utf-8")
        if os.name == "nt":
            mock_fail = pathlib.Path(self._tmp.name) / "mock_codex_fail1.cmd"
            mock_fail.write_text(f'@echo off\r\n"{sys.executable}" "{py_fail}" %*\r\n', encoding="utf-8")
        else:
            mock_fail = pathlib.Path(self._tmp.name) / "mock_codex_fail1.sh"
            mock_fail.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_fail}" "$@"\n', encoding="utf-8")
            mock_fail.chmod(0o755)

        r_skip_ok = run_cli(
            self.home, "resume", tid_ok, "--codex-bin", str(mock_fail), "--jitter", "0", "--prompt", "hi",
            extra_env={"MY_RELAY_TEST_ENV_KEY": "placeholder_non_secret"},
        )
        self.assertEqual(r_skip_ok.returncode, 0, r_skip_ok.stdout + r_skip_ok.stderr)
        self.assertIn("SKIP [OK]", r_skip_ok.stdout)

        r_fail = run_cli(
            self.home, "resume", tid_ok, "--force", "--codex-bin", str(mock_fail), "--jitter", "0", "--prompt", "hi",
            extra_env={"MY_RELAY_TEST_ENV_KEY": "placeholder_non_secret"},
        )
        self.assertEqual(r_fail.returncode, 2, r_fail.stdout + r_fail.stderr)

    def test_relay_terminal_errors_100cap_contextwall_authheader_and_empty_error(self) -> None:
        """覆盖中转站真实终态：EMPTY_ERROR正常闭合(OK)、100次上限(OK不重补)、不支持上下文压缩(UNRECOVERABLE)、接口认证头(SECRET_TAINTED)、已满15轮空429(OK) vs 未满15轮空429(NEED_RESUME)。"""
        # 1) 0.177.4 EMPTY_ERROR + item_completed 正常闭合 -> OK
        t_clean = "10101010-1111-1111-1111-111111111111"
        r_clean = make_0180_session(t_clean, str(self.workdir), 2, 18)
        r_clean.append({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "agent_message"}}})
        r_clean.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": None, "error": None}})
        write_jsonl(self.sessions / f"rollout-{t_clean}.jsonl", r_clean, age_sec=600)

        # 2) 已达 100 次上限 -> OK (封顶绝不再 resume)
        t_cap = "10101010-2222-2222-2222-222222222222"
        r_cap = make_0180_session(t_cap, str(self.workdir), 2, 95)
        r_cap.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r_cap.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "本会话累计调用已达 100 次上限"}}})
        write_jsonl(self.sessions / f"rollout-{t_cap}.jsonl", r_cap, age_sec=600)

        # 3) 本站不支持上下文压缩 -> UNRECOVERABLE (退出码 3)
        t_ctx = "10101010-3333-3333-3333-333333333333"
        r_ctx = make_0180_session(t_ctx, str(self.workdir), 2, 40)
        r_ctx.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r_ctx.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "本站不支持上下文压缩"}}})
        write_jsonl(self.sessions / f"rollout-{t_ctx}.jsonl", r_ctx, age_sec=600)

        # 4) 当前请求包含接口认证头代码 -> SECRET_TAINTED (退出码 3)
        t_hdr = "10101010-4444-4444-4444-444444444444"
        r_hdr = make_0180_session(t_hdr, str(self.workdir), 2, 20)
        r_hdr.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r_hdr.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "当前请求包含接口认证头代码"}}})
        write_jsonl(self.sessions / f"rollout-{t_hdr}.jsonl", r_hdr, age_sec=600)

        # 5) 原本已有 2轮 / 20助手轮，第 3 轮空试探撞 429 -> 扣除空失败 turn 后仍满标 => OK（不白补）
        t_429_ok = "10101010-5555-5555-5555-555555555555"
        r_429_ok = make_0180_session(t_429_ok, str(self.workdir), 2, 20)
        r_429_ok.append({"type": "turn_context", "payload": {"turn": 2}})
        r_429_ok.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r_429_ok.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "exceeded retry limit, last status: 429 Too Many Requests"}}})
        write_jsonl(self.sessions / f"rollout-{t_429_ok}.jsonl", r_429_ok, age_sec=600)

        # 6) 原本只有 1轮 / 9助手轮，第 2 轮空试探撞 429 -> 扣除空失败 turn 后未满标 => NEED_RESUME（进队列补）
        t_429_need = "10101010-6666-6666-6666-666666666666"
        r_429_need = make_0180_session(t_429_need, str(self.workdir), 1, 9)
        r_429_need.append({"type": "turn_context", "payload": {"turn": 1}})
        r_429_need.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r_429_need.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "exceeded retry limit, last status: 429 Too Many Requests"}}})
        write_jsonl(self.sessions / f"rollout-{t_429_need}.jsonl", r_429_need, age_sec=600)

        self.assertEqual(run_cli(self.home, "check", t_clean, "--json").returncode, 0)
        self.assertEqual(run_cli(self.home, "check", t_cap, "--json").returncode, 0)
        self.assertEqual(run_cli(self.home, "check", t_ctx, "--json").returncode, 3)
        self.assertEqual(run_cli(self.home, "check", t_hdr, "--json").returncode, 3)
        self.assertEqual(run_cli(self.home, "check", t_429_ok, "--json").returncode, 0)
        r_need = run_cli(self.home, "check", t_429_need, "--json")
        self.assertEqual(r_need.returncode, 2)
        self.assertEqual(json.loads(r_need.stdout)["status"], "NEED_RESUME")

    def test_thread_dedup_aborted_spawn_agent_subagent_and_5_secret_blindspots(self) -> None:
        """覆盖 Muse 线上实测 4 大真坑：
        1) 同一 thread_id 多个 rollout 副本去重（旧中断 + 新 OK -> 聚合为 1 条 OK；任一副本染毒 -> 整体 SECRET_TAINTED）；
        2) 早期 turn_aborted 的 spawn_agent 缺输出，后续回合干净闭合(task_complete error=None) -> 不再误报中断/缺工具；
        3) subagent 内部线程自动归类 SUBAGENT_SKIP 不进回补队列；
        4) 5 类密钥/认证头盲区（JSON 转义引号、Authorization 头、Cookie、下划线测试 key、带账号密码的 URL）全部提前拦住且零原文回显。
        """
        # 1) 同一 thread_id 两份副本：旧副本中断 6 轮，新副本已完成 20 轮 -> 合并为 1 条 OK
        t_dup_ok = "20202020-1111-1111-1111-111111111111"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(1200)}-{t_dup_ok}.jsonl", make_0180_session(t_dup_ok, str(self.workdir), 1, 6, unclosed=True, missing_tool=True), age_sec=1200)
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_dup_ok}.jsonl", make_0180_session(t_dup_ok, str(self.workdir), 2, 20), age_sec=600)

        # 2) 同一 thread_id 两份副本：其中一份带 JSON 转义引号示例密钥 -> 整体粘性 SECRET_TAINTED
        t_dup_sec = "20202020-2222-2222-2222-222222222222"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(1200)}-{t_dup_sec}.jsonl", make_0180_session(t_dup_sec, str(self.workdir), 2, 18), age_sec=1200)
        escaped_kv = 'api' + '_key = "' + 'demoSecretVal987654"'
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_dup_sec}.jsonl", make_0180_session(t_dup_sec, str(self.workdir), 2, 10, secret_text=escaped_kv), age_sec=600)

        # 3) 早期回合调用 spawn_agent 后被 turn_aborted（无 task_complete 且无 tool_output），随后新回合干净闭合 -> OK 且 missing_tool=0
        t_aborted_spawn = "20202020-3333-3333-3333-333333333333"
        recs_spawn = [
            {"type": "session_meta", "payload": {"id": t_aborted_spawn, "cwd": str(self.workdir), "source": "exec"}},
            {"type": "turn_context", "payload": {"turn": 0}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "call_sp_1"}},
            {"type": "event_msg", "payload": {"type": "turn_aborted"}},
            {"type": "turn_context", "payload": {"turn": 1}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
        ] + [
            item
            for i in range(18)
            for item in (
                {"type": "token_usage_record", "payload": {"total_tokens": (i + 1) * 200}},
                {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"sp_ok_{i}"}},
                {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"sp_ok_{i}"}},
            )
        ] + [
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "finished cleanly"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "finished cleanly", "error": {}}},
        ]
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_aborted_spawn}.jsonl", recs_spawn, age_sec=600)

        # 4) 子代理线程默认按真实轮数评估（不误藏已合格或待救的 spawn_agent 线程），仅在显式 --skip-subagent 时跳过；
        #    另外新增 0 轮(不计入/太短不计)线程 -> 默认自动 ZERO_ROUND_SKIP 不浪费槽位
        t_sub = "20202020-4444-4444-4444-444444444444"
        sub_recs = make_0180_session(t_sub, str(self.workdir), 2, 18)
        sub_recs[0]["payload"]["source"] = {"subagent": {"parent": t_dup_ok}}
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_sub}.jsonl", sub_recs, age_sec=600)

        t_zero = "20202020-9999-9999-9999-999999999999"
        zero_recs = [
            {"type": "session_meta", "payload": {"id": t_zero, "cwd": str(self.workdir), "source": "exec"}},
            {"type": "turn_context", "payload": {"turn": 0}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "429 Too Many Requests"}}},
        ]
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_zero}.jsonl", zero_recs, age_sec=600)

        # 5) 其余 4 类认证头/凭据盲区样本（运行时动态拼接，测试文件源码无连续凭据字面量）
        samples = [
            ("20202020-5555-5555-5555-555555555555", "Authori" + "zation: Bea" + "rer testTok123456"),
            ("20202020-6666-6666-6666-666666666666", "Coo" + "kie: sess_id=" + "AbCdEf1234567890"),
            ("20202020-7777-7777-7777-777777777777", "sk" + "_test_" + "9876543210abcdef"),
            ("20202020-8888-8888-8888-888888888888", "ht" + "tps://alice:" + "passWord123@example.com/api"),
        ]
        for tid, payload_txt in samples:
            write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 2, 10, secret_text=payload_txt), age_sec=600)

        r_dup_ok = run_cli(self.home, "check", t_dup_ok, "--json")
        self.assertEqual(r_dup_ok.returncode, 0, r_dup_ok.stdout + r_dup_ok.stderr)
        d_ok = json.loads(r_dup_ok.stdout)
        self.assertEqual((d_ok["status"], d_ok["duplicate_files"], d_ok["assistant_rounds"]), ("OK", 2, 20))

        self.assertEqual(run_cli(self.home, "check", t_dup_sec, "--json").returncode, 3)
        self.assertEqual(run_cli(self.home, "resume", t_dup_sec, "--prompt", "no").returncode, 3)

        r_sp = run_cli(self.home, "check", t_aborted_spawn, "--json")
        self.assertEqual(r_sp.returncode, 0, r_sp.stdout + r_sp.stderr)
        d_sp = json.loads(r_sp.stdout)
        self.assertEqual((d_sp["status"], d_sp["missing_tool_count"], d_sp["interrupted"]), ("OK", 0, False))

        # 默认不藏 subagent（18 轮合格应判 OK），仅 --skip-subagent 时返回 3(SUBAGENT_SKIP)
        r_sub_def = run_cli(self.home, "check", t_sub, "--json")
        self.assertEqual(r_sub_def.returncode, 0)
        self.assertEqual((json.loads(r_sub_def.stdout)["status"], json.loads(r_sub_def.stdout)["is_subagent"]), ("OK", True))
        r_sub_skip = run_cli(self.home, "--skip-subagent", "check", t_sub, "--json")
        self.assertEqual(r_sub_skip.returncode, 3)
        self.assertEqual(json.loads(r_sub_skip.stdout)["status"], "SUBAGENT_SKIP")
        self.assertEqual(run_cli(self.home, "--skip-subagent", "resume", t_sub, "--prompt", "no").returncode, 3)

        # 0 轮会话自动归类 ZERO_ROUND_SKIP，不浪费并发槽位
        r_zero = run_cli(self.home, "check", t_zero, "--json")
        self.assertEqual(r_zero.returncode, 3)
        self.assertEqual(json.loads(r_zero.stdout)["status"], "ZERO_ROUND_SKIP")
        self.assertEqual(run_cli(self.home, "resume", t_zero, "--prompt", "no").returncode, 3)

        for tid, _ in samples:
            r_s = run_cli(self.home, "check", tid, "--json")
            self.assertEqual(r_s.returncode, 3, f"Expected SECRET_TAINTED for {tid}, got {r_s.stdout}")
            self.assertEqual(json.loads(r_s.stdout)["status"], "SECRET_TAINTED")

        # plan 必须将 11 个文件去重折叠为 9 个唯一会话，且待回补队列为 0（3 OK + 5 SECRET_TAINTED + 1 ZERO_ROUND_SKIP）
        r_plan = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "0", "--json")
        self.assertEqual(r_plan.returncode, 0)
        p = json.loads(r_plan.stdout)
        self.assertEqual(p["scanned_total_files"], 11)
        self.assertEqual(p["scanned_total_sessions"], 9)
        self.assertEqual(p["duplicate_files_collapsed"], 2)
        self.assertEqual(p["total_resumable_candidates"], 0)
        self.assertEqual(p["breakdown_by_status"]["OK"], 3)
        self.assertEqual(p["breakdown_by_status"]["SECRET_TAINTED"], 5)
        self.assertEqual(p["breakdown_by_status"]["ZERO_ROUND_SKIP"], 1)

    def test_no_redundant_resume_on_single_turn_15plus_and_429_exempt(self) -> None:
        """杜绝重复回补已合格会话：
        1) 单轮 codex exec(turn_context=1) 已满 18 轮且干净闭合 -> 站方已计用户2轮合格 => 默认 OK，绝不进回补队列；
        2) 已满 20 轮且末轮中途撞 429(response_too_many_failed_attempts) 无缺工具 -> 按站方 429 宽免判 OK，绝不重补；
        3) 未满 15 轮(8轮)且末轮中途撞 429 -> 仍为 INTERRUPTED_RESUMABLE，照常回补。
        """
        t_single_ok = "30303030-1111-1111-1111-111111111111"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_single_ok}.jsonl", make_0180_session(t_single_ok, str(self.workdir), 1, 18), age_sec=600)

        t_429_mid_ok = "30303030-2222-2222-2222-222222222222"
        r429_ok = make_0180_session(t_429_mid_ok, str(self.workdir), 1, 16)
        r429_ok.append({"type": "turn_context", "payload": {"turn": 1}})
        r429_ok.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r429_ok.append({"type": "token_usage_record", "payload": {"total_tokens": 9999}})
        r429_ok.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "response_too_many_failed_attempts", "message": "exceeded retry limit, last status: 429 Too Many Requests"}}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_429_mid_ok}.jsonl", r429_ok, age_sec=600)

        t_429_short = "30303030-3333-3333-3333-333333333333"
        r429_short = make_0180_session(t_429_short, str(self.workdir), 1, 7)
        r429_short.append({"type": "turn_context", "payload": {"turn": 1}})
        r429_short.append({"type": "event_msg", "payload": {"type": "task_started"}})
        r429_short.append({"type": "token_usage_record", "payload": {"total_tokens": 8888}})
        r429_short.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "response_too_many_failed_attempts", "message": "exceeded retry limit, last status: 429 Too Many Requests"}}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_429_short}.jsonl", r429_short, age_sec=600)

        # 4) 排序校验：4 轮中断单必须排在 53 轮中断单前面，杜绝高轮数老单霸占队头饿死低轮数未通过单
        t_intr_4 = "30303030-4444-4444-4444-444444444444"
        t_intr_53 = "30303030-5555-5555-5555-555555555555"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_intr_4}.jsonl", make_0180_session(t_intr_4, str(self.workdir), 1, 4, unclosed=True), age_sec=600)
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_intr_53}.jsonl", make_0180_session(t_intr_53, str(self.workdir), 5, 53, unclosed=True), age_sec=600)

        self.assertEqual(run_cli(self.home, "check", t_single_ok, "--json").returncode, 0)
        self.assertEqual(run_cli(self.home, "check", t_429_mid_ok, "--json").returncode, 0)
        self.assertEqual(run_cli(self.home, "check", t_429_short, "--json").returncode, 2)

        r_plan = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "0", "--json")
        self.assertEqual(r_plan.returncode, 0)
        p = json.loads(r_plan.stdout)
        self.assertEqual(p["total_resumable_candidates"], 3)
        self.assertEqual(p["under_target_candidates"], 2)
        self.assertEqual(p["over_target_interrupted_candidates"], 1)
        # 队列顺序必须是：8轮(<15) -> 4轮(<15) -> 53轮(>=15)
        self.assertEqual([x["thread_id"] for x in p["dispatch_resume_queue"]], [t_429_short, t_intr_4, t_intr_53])
        self.assertEqual(p["breakdown_by_status"]["OK"], 2)

        # 5) --only-under-target 硬开关：彻底排除 53 轮会话，只派发 <15 轮单
        r_plan_under = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "0", "--only-under-target", "--json")
        self.assertEqual(r_plan_under.returncode, 0)
        pu = json.loads(r_plan_under.stdout)
        self.assertEqual([x["thread_id"] for x in pu["dispatch_resume_queue"]], [t_429_short, t_intr_4])

        # 6) 连续 2 次无进展失败自动熔断拉黑 UNRECOVERABLE（防通宵常驻巡检死循环）
        py_fail = pathlib.Path(self._tmp.name) / "mock_codex_noprog.py"
        py_fail.write_text('import sys\nprint("opaque error", file=sys.stderr)\nsys.exit(1)\n', encoding="utf-8")
        if os.name == "nt":
            mock_fail = pathlib.Path(self._tmp.name) / "mock_codex_noprog.cmd"
            mock_fail.write_text(f'@echo off\r\n"{sys.executable}" "{py_fail}" %*\r\n', encoding="utf-8")
        else:
            mock_fail = pathlib.Path(self._tmp.name) / "mock_codex_noprog.sh"
            mock_fail.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_fail}" "$@"\n', encoding="utf-8")
            mock_fail.chmod(0o755)

        r_try1 = run_cli(self.home, "resume", t_intr_4, "--codex-bin", str(mock_fail), "--jitter", "0", "--prompt", "retry1")
        self.assertEqual(r_try1.returncode, 2)
        r_try2 = run_cli(self.home, "resume", t_intr_4, "--codex-bin", str(mock_fail), "--jitter", "0", "--prompt", "retry2")
        self.assertEqual(r_try2.returncode, 3)
        self.assertEqual(json.loads(run_cli(self.home, "check", t_intr_4, "--json").stdout)["status"], "UNRECOVERABLE")

    def test_parallel_normal_and_resume_quota_high_and_low_concurrency(self) -> None:
        """验证高并发(20)与低并发(6)下，--max-resume-slots 能让回补与正常新任务稳定并行互不饿死，且自动扣减在跑回补锁数。"""
        # 制造 8 条待回补单 + 1 条正在跑的回补(带活原子锁)
        t_running_res = "40404040-0000-0000-0000-000000000000"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_running_res}.jsonl", make_0180_session(t_running_res, str(self.workdir), 1, 6, unclosed=True), age_sec=600)
        ok, _ = guard.acquire_thread_lock(str(self.home), t_running_res)
        self.assertTrue(ok)
        for i in range(1, 9):
            tid = f"40404040-{i:04d}-0000-0000-000000000000"
            write_jsonl(self.sessions / f"rollout-{_recent_stamp(600 + i)}-{tid}.jsonl", make_0180_session(tid, str(self.workdir), 1, 5 + i % 6), age_sec=600)

        # 1) 高并发 20 + 回补上限 4：已有 1 路在跑回补 -> 新派 3 路回补(总回补=4) + 留 16 路给正常新任务(总并发=20)
        r_hi = run_cli(self.home, "--max-concurrency", "20", "plan", "--hours", "24", "--only-under-target", "--max-resume-slots", "4", "--json")
        self.assertEqual(r_hi.returncode, 0, r_hi.stdout + r_hi.stderr)
        phi = json.loads(r_hi.stdout)
        self.assertEqual(phi["active_resume_slots"], 1)
        self.assertEqual(phi["dispatch_batch_size"], 3)
        self.assertEqual(phi["allow_new_session_slots"], 16)
        self.assertEqual(phi["active_slots"] + phi["dispatch_batch_size"] + phi["allow_new_session_slots"], 20)

        # 2) 低并发 6 + 回补上限 2：已有 1 路在跑回补 -> 新派 1 路回补(总回补=2) + 留 4 路给正常新任务(总并发=6)
        r_lo = run_cli(self.home, "--max-concurrency", "6", "plan", "--hours", "24", "--only-under-target", "--max-resume-slots", "2", "--json")
        self.assertEqual(r_lo.returncode, 0, r_lo.stdout + r_lo.stderr)
        plo = json.loads(r_lo.stdout)
        self.assertEqual(plo["dispatch_batch_size"], 1)
        self.assertEqual(plo["allow_new_session_slots"], 4)
        self.assertEqual(plo["active_slots"] + plo["dispatch_batch_size"] + plo["allow_new_session_slots"], 6)

        # 3) resume 过程中若 stderr 返回“100 次上限”，必须立刻永久封存进 UNRECOVERABLE，避免反复派单
        t_cap_rt = "40404040-9999-0000-0000-000000000000"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_cap_rt}.jsonl", make_0180_session(t_cap_rt, str(self.workdir), 2, 28, unclosed=True), age_sec=600)
        py_cap = pathlib.Path(self._tmp.name) / "mock_codex_cap100.py"
        py_cap.write_text('import sys\nprint("本会话累计调用已达 100 次上限", file=sys.stderr)\nsys.exit(1)\n', encoding="utf-8")
        if os.name == "nt":
            mock_cap = pathlib.Path(self._tmp.name) / "mock_codex_cap100.cmd"
            mock_cap.write_text(f'@echo off\r\n"{sys.executable}" "{py_cap}" %*\r\n', encoding="utf-8")
        else:
            mock_cap = pathlib.Path(self._tmp.name) / "mock_codex_cap100.sh"
            mock_cap.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_cap}" "$@"\n', encoding="utf-8")
            mock_cap.chmod(0o755)
        r_cap = run_cli(self.home, "resume", t_cap_rt, "--codex-bin", str(mock_cap), "--jitter", "0", "--prompt", "try")
        self.assertEqual(r_cap.returncode, 0, r_cap.stdout + r_cap.stderr)
        self.assertEqual(json.loads(run_cli(self.home, "check", t_cap_rt, "--json").stdout)["status"], "UNRECOVERABLE")

    def test_buffer_does_not_reopen_closed_sessions(self) -> None:
        ids = [f"60606060-1111-1111-1111-{i:012d}" for i in range(6)]
        for i, (rounds, interrupted) in enumerate([(15, False)] * 4 + [(14, True), (21, True)]):
            write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{ids[i]}.jsonl",
                        make_0180_session(ids[i], str(self.workdir), 2, rounds, unclosed=interrupted))
        opts = ("--min-assistant-rounds", "16", "--max-concurrency", "20")
        for action in ("plan", "recover"):
            result = run_cli(self.home, *opts, action, "--hours", "0", "--only-under-target",
                             "--max-resume-slots", "4", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            p = json.loads(result.stdout)
            self.assertEqual((p["requested_min_assistant_rounds"], p["effective_min_assistant_rounds"]), (16, 15))
            self.assertEqual((p["buffer_only_count"], p["under_target_candidates"]), (4, 1))
            self.assertEqual(p["breakdown_by_status"], {"OK": 4, "INTERRUPTED_RESUMABLE": 2})
            self.assertEqual([x["thread_id"] for x in p["dispatch_resume_queue"]], [ids[4]])
            self.assertEqual([x["thread_id"] for x in p["review_queue"]], [ids[5]])
            self.assertEqual(p["over_target_interrupted_candidates"], 1)
        check = run_cli(self.home, *opts, "check", ids[0], "--json")
        self.assertEqual(json.loads(check.stdout)["status"], "OK")
        dump = self.workdir / "args.json"
        mock = self._create_mock_codex("ok", dump)
        result = run_cli(self.home, *opts, "resume", ids[0], "--codex-bin", str(mock),
                         "--prompt", "stale queue", "--jitter", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(dump.exists())

    def test_interruption_filters_audit_and_stale_resume(self) -> None:
        ids = [f"60606060-2222-2222-2222-{i:012d}" for i in range(6)]
        for i, rounds in enumerate((9, 12, 13, 8, 15, 11)):
            rec = make_0180_session(ids[i], str(self.workdir), 2, rounds,
                                    unclosed=i in (1, 2, 3, 4), missing_tool=i == 3)
            if i == 2:
                rec.extend([{"type": "token_usage_record", "payload": {}}] * 3)
            if i == 5:
                rec.extend([{"type": "event_msg", "payload": {"type": "task_started"}},
                            {"type": "token_usage_record", "payload": {}},
                            {"type": "event_msg", "payload": {"type": "task_complete", "error": "HTTP 429 Too Many Requests"}}])
            write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{ids[i]}.jsonl", rec)
        flags = ("--only-under-target", "--interrupted-only")
        def plan(*more):
            res = run_cli(self.home, "plan", "--hours", "0", *flags, *more, "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout)
        p = plan()
        self.assertEqual([x["thread_id"] for x in p["dispatch_resume_queue"]], [ids[1]])
        self.assertEqual(p["review_counts"], {"no_interruption": 1, "estimates_disagree": 1,
                         "missing_tool_output": 1, "at_or_above_floor": 1, "check_rate_limit": 1})
        audit = plan("--audit-only")
        self.assertEqual(audit["dispatch_resume_queue"], [])
        self.assertEqual(len(audit["review_queue"]), 6)
        self.assertEqual(audit["eligible_resume_count"], 1)
        self.assertEqual(audit["dispatch_batch_size"], 0)
        self.assertEqual(audit["allow_new_session_slots"], audit["free_slots"])
        self.assertEqual(audit["deferred_resume_count"], 0)
        dump = self.workdir / "args.json"
        mock = self._create_mock_codex("ok", dump)
        for i in (0, 2, 3, 4, 5):
            result = run_cli(self.home, "resume", ids[i], *flags, "--codex-bin", str(mock),
                             "--prompt", "stale queue", "--jitter", "0")
            self.assertEqual(result.returncode, 10, result.stdout + result.stderr)
        self.assertFalse(dump.exists())

    def test_tail_diagnostics_and_empty_retries(self) -> None:
        # Same totals after success can conceal either an empty retry or an actual stream failure.
        cases = [("empty", 15), ("stream", 18), ("auth", 17), ("recovered", 19),
                 ("missing", 47), ("open", 18), ("open_text", 18), ("mismatch", 2)]
        ids = {}
        for i, (name, rounds) in enumerate(cases):
            tid = ids[name] = f"7070707{i}-1111-1111-1111-{i:012d}"
            rec = make_0180_session(tid, str(self.workdir), 2, rounds,
                                    unclosed=name in ("missing", "open", "open_text", "mismatch"),
                                    missing_tool=name == "missing")
            def event(kind, **extras):
                rec.append({"type": "event_msg", "payload": {"type": kind, **extras}})
            if name in ("empty", "stream", "auth", "recovered"):
                for _ in range(2 if name == "empty" else 1):
                    event("task_started")
                    if name != "empty":
                        event("agent_message", message="part")
                    err = "HTTP 403 Forbidden" if name == "auth" else "stream disconnected"
                    event("task_complete", error={"message": err + " private-detail"})
                if name == "recovered":
                    event("task_started")
                    event("task_complete", last_agent_message="done")
            elif name == "open_text":
                event("agent_message", message="not necessarily final")
            elif name == "mismatch":
                rec.extend([{"type": "token_usage_record", "payload": {}}] * 15)
            event("token_count", info=None)
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", rec)
        args = ("--interrupted-only", "--only-under-target")
        result = run_cli(self.home, "plan", "--hours", "0", *args, "--audit-only", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["tail_counts"], {"empty_failed_attempt": 1, "completion_error": 2,
                         "open_turn": 2, "open_after_message": 1, "missing_tool_output": 1})
        self.assertEqual(data["breakdown_by_status"], {"OK": 1, "REVIEW_REQUIRED": 3, "INTERRUPTED_RESUMABLE": 4})
        self.assertEqual(data["eligible_resume_count"], 0)
        rows = {r["thread"]: r for r in data["tail_report"]}
        self.assertEqual(rows[ids["empty"][:12]]["empty_failures"], 2)
        self.assertEqual(rows[ids["auth"][:12]]["error"], "auth")
        self.assertEqual(rows[ids["stream"][:12]]["error"], "stream")
        self.assertEqual(rows[ids["missing"][:12]]["hold"], "missing_tool_output")
        self.assertEqual(rows[ids["mismatch"][:12]]["hold"], "estimates_disagree")
        self.assertNotIn("private-detail", result.stdout + str(guard.load_scan_cache(str(self.home))))
        self.assertNotIn(str(self.workdir), json.dumps(data["tail_report"]))
        dump = self.workdir / "capture.json"
        mock = self._create_mock_codex("ok", dump)
        for name in ("empty", "auth", "open_text"):
            res = run_cli(self.home, "resume", ids[name], "--codex-bin", str(mock), "--jitter", "0", "--prompt", "review")
            self.assertEqual(res.returncode, 10, res.stdout + res.stderr)
        self.assertFalse(dump.exists())

    def test_seven_cloud_shapes_require_evidence_even_above_floor(self) -> None:
        shapes = [(2, 17, 0), (18, 23, 0), (18, 23, 0), (29, 33, 1),
                  (47, 52, 1), (67, 67, 1), (19, 20, 2)]
        for i, (rounds, api, missing) in enumerate(shapes):
            tid = f"9100000{i}-0000-4000-8000-111111111111"
            rows = make_0180_session(tid, str(self.workdir), 2, rounds, unclosed=True)
            for _ in range(api - rounds):
                rows.append({"type": "token_usage_record", "payload": {}})
            if missing:
                rows = [row for row in rows if not (
                    row["payload"].get("type") == "custom_tool_call_output"
                    and row["payload"].get("call_id") in {f"c_{rounds - j - 1}" for j in range(missing)}
                )]
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", rows)
        r = run_cli(self.home, "plan", "--hours", "0", "--verified-only", "--audit-summary")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["eligible_resume_count"], 0)
        self.assertEqual(d["review_counts"], {"missing_tool_output": 4, "no_verified_verdict": 3})
        self.assertEqual(d["site_verdict_counts"], {"unknown": 7})
        self.assertEqual(sum(row["missing"] for row in d["tail_report"]), 5)
        self.assertEqual(d["dispatch_batch_size"], 0)
        self.assertNotIn(tid, r.stdout)

    def test_review_exact_match_protects_all_queues_and_direct_resume(self) -> None:
        tids = [f"9200000{i}-0000-4000-8000-111111111111" for i in range(5)]
        verdicts = ("pass", "pending", "exempt", "excluded", "fail")
        for tid, verdict in zip(tids, verdicts):
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl",
                        make_0180_session(tid, str(self.workdir), 2, 8, unclosed=True))
            res = run_cli(self.home, "record-review", tid, "--verdict", verdict)
            self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(run_cli(self.home, "record-review", tids[0][:12], "--verdict", "pass").returncode, 4)
        self.assertEqual(run_cli(self.home, "record-review", tids[0], "--verdict", "interrupted",
                                 "--unfinished").returncode, 10)
        for action in ("plan", "recover"):
            res = run_cli(self.home, action, "--hours", "0", "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            p = json.loads(res.stdout)
            self.assertEqual(p["dispatch_resume_queue"], [])
            self.assertEqual(p["site_verdict_counts"], {v: 1 for v in verdicts})
        for tid in tids:
            res = run_cli(self.home, "resume", tid, "--prompt", "do not run", "--codex-bin", "must-not-run",
                          "--force", "--jitter", "0")
            self.assertEqual(res.returncode, 10, res.stdout + res.stderr)
        r = json.loads(run_cli(self.home, "check", tids[0], "--json").stdout)
        self.assertEqual(r["site_verdict"], "pass")
        self.assertFalse(r["resumable"])

    def test_confirmed_interruption_restores_same_thread_once(self) -> None:
        tid = "93000000-0000-4000-8000-111111111111"
        path = self.sessions / f"rollout-{tid}.jsonl"
        write_jsonl(path, make_0180_session(tid, str(self.workdir), 2, 18, unclosed=True))
        dump = self.workdir / "capture.json"
        mock = self._create_mock_codex("ok", dump, path)
        resume = ("resume", tid, "--verified-only", "--prompt", "finish pending tests",
                  "--codex-bin", str(mock), "--jitter", "0")
        def record(*args):
            return run_cli(self.home, "record-review", tid, "--verdict", "interrupted", *args)
        self.assertEqual(run_cli(self.home, *resume).returncode, 10)
        self.assertEqual(record().returncode, 0)
        self.assertEqual(run_cli(self.home, *resume).returncode, 10)
        self.assertFalse(dump.exists())
        self.assertEqual(record("--unfinished").returncode, 0)
        plan = json.loads(run_cli(self.home, "plan", "--hours", "0", "--verified-only", "--json").stdout)
        self.assertEqual([r["thread_id"] for r in plan["dispatch_resume_queue"]], [tid])
        res = run_cli(self.home, *resume)
        self.assertEqual(res.returncode, 0, res.stderr)
        client_args = json.loads(dump.read_text(encoding="utf8"))
        self.assertEqual(client_args[client_args.index("resume") + 1], tid)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", client_args)
        dump.unlink()
        self.assertEqual(run_cli(self.home, *resume).returncode, 10)
        self.assertFalse(dump.exists())

    def test_review_rejects_changed_copies_corruption_and_repeated_attempt(self) -> None:
        tid = "94000000-0000-4000-8000-111111111111"
        path = self.sessions / f"rollout-{tid}.jsonl"
        rows = make_0180_session(tid, str(self.workdir), 2, 8, unclosed=True)
        write_jsonl(path, rows)
        record = ("record-review", tid, "--verdict", "interrupted", "--unfinished")
        self.assertEqual(run_cli(self.home, *record).returncode, 0)
        extra = self.sessions / f"rollout-copy-{tid}.jsonl"
        write_jsonl(extra, rows, age_sec=1800)
        dump = self.workdir / "capture.json"
        mock = self._create_mock_codex("unchanged", dump)
        resume = ("resume", tid, "--verified-only", "--prompt", "review",
                  "--codex-bin", str(mock), "--jitter", "0")
        self.assertEqual(run_cli(self.home, *resume).returncode, 10)
        self.assertFalse(dump.exists())
        self.assertEqual(run_cli(self.home, *record).returncode, 0)
        self.assertEqual(run_cli(self.home, *resume).returncode, 2)
        self.assertTrue(dump.exists())
        dump.unlink()
        self.assertEqual(run_cli(self.home, *resume).returncode, 10)
        reissue = run_cli(self.home, *record)
        self.assertEqual(reissue.returncode, 10, reissue.stderr)
        self.assertIn("already_attempted", reissue.stderr)
        guard.review_path(str(self.home), tid).write_text("not-json", encoding="utf8")
        self.assertEqual(run_cli(self.home, *resume).returncode, 10)
        self.assertFalse(dump.exists())

    def test_live_workers_and_reserved_slots_overlap_only_on_resume(self) -> None:
        first = "98000000-0000-4000-8000-111111111111"
        second = "99000000-0000-4000-8000-111111111111"
        live = [{"cmdline": f"codex exec normal task {i} about {first}"} for i in range(19)]
        self.assertEqual(guard.occupied_slots(live, {first, second}), 21)
        self.assertEqual(guard.occupied_slots(live, {first}), 20)
        child = {"cmdline": f'codex exec resume "{first}" continue'}
        self.assertEqual(guard.occupied_slots(live + [child], {first}), 20)
        self.assertEqual(guard.occupied_slots(live + [child], {first, second}), 21)
        self.assertEqual(guard.occupied_slots(live + [child, child], {first}), 21)

    def test_success_of_existing_worker_cannot_cancel_active_backoff(self) -> None:
        before = guard.trip_429(str(self.home), "rate limit", 20)
        after = guard.record_success(str(self.home), 20)
        self.assertEqual(after["state"], "COOLDOWN_429")
        self.assertEqual(before["cooldown_until"], after["cooldown_until"])
        self.assertEqual(after["recommended_max_concurrency"], 10)

    def test_review_expiry_and_prelaunch_capacity(self) -> None:
        tid = "96000000-0000-4000-8000-111111111111"
        other = "97000000-0000-4000-8000-111111111111"
        write_jsonl(self.sessions / f"rollout-{tid}.jsonl",
                    make_0180_session(tid, str(self.workdir), 2, 21, unclosed=True))
        record = ("record-review", tid, "--verdict", "interrupted", "--unfinished")
        self.assertEqual(run_cli(self.home, *record).returncode, 0)
        path = guard.review_path(str(self.home), tid)
        receipt = json.loads(path.read_text(encoding="utf8"))
        receipt["reviewed_at"] -= 86401
        path.write_text(json.dumps(receipt), encoding="utf8")
        args = ("resume", tid, "--verified-only", "--max-resume-slots", "1",
                "--codex-bin", "must-not-run", "--prompt", "review", "--jitter", "0")
        res = run_cli(self.home, *args)
        self.assertEqual(res.returncode, 10, res.stderr)
        self.assertIn("review_expired", res.stderr)
        self.assertEqual(run_cli(self.home, *record).returncode, 0)
        self.assertTrue(guard.acquire_thread_lock(str(self.home), other)[0])
        try:
            res = run_cli(self.home, *args)
            self.assertEqual(res.returncode, 6, res.stderr)
            self.assertFalse(list(path.parent.glob("*.used")))
        finally:
            guard.release_thread_lock(str(self.home), other)

    def test_completion_does_not_erase_missing_current_tool_output(self) -> None:
        tid = "95000000-0000-4000-8000-111111111111"
        rows = make_0180_session(tid, str(self.workdir), 2, 20, unclosed=True, missing_tool=True)
        rows.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}})
        write_jsonl(self.sessions / f"rollout-{tid}.jsonl", rows)
        detail = json.loads(run_cli(self.home, "check", tid, "--json").stdout)
        self.assertEqual((detail["missing_tool_count"], detail["tail_kind"]), (1, "missing_tool_output"))
        self.assertEqual(run_cli(self.home, "record-review", tid, "--verdict", "interrupted",
                                 "--unfinished").returncode, 10)
        self.assertEqual(run_cli(self.home, "resume", tid, "--verified-only", "--prompt", "review",
                                 "--codex-bin", "must-not-run").returncode, 10)

    def test_find_response_exact_unique_multi_copy_and_record_review(self) -> None:
        tid_int = "9a000000-0000-4000-8000-111111111111"
        tid_pass = "9a000000-0000-4000-8000-222222222222"
        rid_int = "resp_test_unique_interrupted_0001"
        rid_pass = "resp_test_unique_passed_0002"

        rows_int = make_0180_session(tid_int, str(self.workdir), 2, 18, unclosed=True)
        rows_int.append({
            "type": "token_usage_record",
            "payload": {"response_id": rid_int, "thread_id": tid_int, "session_id": tid_int},
        })
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(7200)}-{tid_int}.jsonl", rows_int, age_sec=7200)
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(3600)}-{tid_int}.jsonl", rows_int, age_sec=3600)

        rows_pass = make_0180_session(tid_pass, str(self.workdir), 2, 10, unclosed=True)
        rows_pass.append({
            "type": "token_usage_record",
            "payload": {"response_id": rid_pass, "thread_id": tid_pass, "session_id": tid_pass},
        })
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(1800)}-{tid_pass}.jsonl", rows_pass, age_sec=1800)

        found = run_cli(self.home, "find-response", rid_int, "--json")
        self.assertEqual(found.returncode, 0, found.stderr)
        data = json.loads(found.stdout)
        self.assertTrue(data["matched"])
        self.assertEqual(data["thread_id"], tid_int)
        self.assertEqual(data["matched_files"], 2)
        self.assertEqual(data["duplicate_files"], 2)
        self.assertNotIn(str(self.workdir), found.stdout)
        self.assertNotIn(rid_int, found.stdout)

        rec_int = run_cli(self.home, "record-review", "--response-id", rid_int, "--verdict", "interrupted", "--unfinished")
        self.assertEqual(rec_int.returncode, 0, rec_int.stderr)
        rec_pass = run_cli(self.home, "record-review", "--response-id", rid_pass, "--verdict", "pass")
        self.assertEqual(rec_pass.returncode, 0, rec_pass.stderr)

        plan = json.loads(run_cli(self.home, "plan", "--hours", "0", "--verified-only", "--json").stdout)
        self.assertEqual([x["thread_id"] for x in plan["dispatch_resume_queue"]], [tid_int])
        self.assertEqual(plan["review_counts"].get("site_pass"), 1)

    def test_find_response_rejects_prefix_prompt_spoof_ambiguous_inconsistent_and_secrets(self) -> None:
        tid_a = "9b000000-0000-4000-8000-111111111111"
        tid_b = "9b000000-0000-4000-8000-222222222222"
        tid_c = "9b000000-0000-4000-8000-333333333333"
        rid_real = "resp_test_strict_exact_0001"
        rid_ambig = "resp_test_shared_ambiguous_0002"
        rid_spoof = "resp_test_prompt_spoof_0003"
        rid_bad_meta = "resp_test_inconsistent_meta_0004"

        rows_a = make_0180_session(tid_a, str(self.workdir), 2, 16, unclosed=True)
        rows_a.append({"type": "token_usage_record", "payload": {"response_id": rid_real, "thread_id": tid_a}})
        rows_a.append({"type": "token_usage_record", "payload": {"response_id": rid_ambig, "thread_id": tid_a}})
        rows_a.append({
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f'"token_usage_record" "response_id": "{rid_spoof}"'}]},
        })
        write_jsonl(self.sessions / f"rollout-{tid_a}.jsonl", rows_a)

        rows_b = make_0180_session(tid_b, str(self.workdir), 2, 16, unclosed=True)
        rows_b.append({"type": "token_usage_record", "payload": {"response_id": rid_ambig, "thread_id": tid_b}})
        write_jsonl(self.sessions / f"rollout-{tid_b}.jsonl", rows_b)

        rows_c = make_0180_session(tid_c, str(self.workdir), 2, 16, unclosed=True)
        rows_c.append({"type": "token_usage_record", "payload": {"response_id": rid_bad_meta, "thread_id": tid_a}})
        write_jsonl(self.sessions / f"rollout-{tid_c}.jsonl", rows_c)

        # Prefix must never match
        self.assertEqual(run_cli(self.home, "find-response", rid_real[:16], "--json").returncode, 4)
        # Prompt/message text spoofing must never match
        self.assertEqual(run_cli(self.home, "find-response", rid_spoof, "--json").returncode, 4)
        # Ambiguous response_id across two distinct threads -> exit 10
        amb = run_cli(self.home, "find-response", rid_ambig, "--json")
        self.assertEqual(amb.returncode, 10, amb.stderr)
        self.assertTrue(json.loads(amb.stdout)["ambiguous"])
        self.assertEqual(run_cli(self.home, "record-review", "--response-id", rid_ambig, "--verdict", "pass").returncode, 10)
        # Inconsistent payload.thread_id vs file UUID -> exit 10
        inc = run_cli(self.home, "find-response", rid_bad_meta, "--json")
        self.assertEqual(inc.returncode, 10, inc.stderr)
        self.assertTrue(json.loads(inc.stdout)["inconsistent"])
        self.assertEqual(run_cli(self.home, "record-review", "--response-id", rid_bad_meta, "--verdict", "pass").returncode, 10)
        # Secret-like input must be rejected (4) and never echoed
        fake_key = "sk-" + "proj-" + "A" * 24
        sec = run_cli(self.home, "find-response", fake_key, "--json")
        self.assertEqual(sec.returncode, 4)
        self.assertNotIn(fake_key, sec.stdout + sec.stderr)
        # Mutual exclusion of positional thread_id and --response-id
        self.assertEqual(run_cli(self.home, "record-review", "--verdict", "pass").returncode, 4)
        self.assertEqual(run_cli(self.home, "record-review", tid_a, "--response-id", rid_real, "--verdict", "pass").returncode, 4)

    def test_doctor_checks_relay_config_websocket_approvals_env_and_agents(self) -> None:
        # 1. Incomplete relay config -> missing approvals_reviewer, websockets, env_key, AGENTS.md
        cfg = self.home / "config.toml"
        cfg.write_text(
            'model_provider = "pirten"\n\n'
            '[model_providers.pirten]\n'
            'wire_api = "responses"\n'
            'requires_openai_auth = false\n'
            'env_key = "TEST_DOCTOR_KEY_MISSING"\n',
            encoding="utf-8",
        )
        r_bad = run_cli(self.home, "doctor", "--workdir", str(self.workdir), "--json")
        self.assertEqual(r_bad.returncode, 2, r_bad.stdout + r_bad.stderr)
        d_bad = json.loads(r_bad.stdout)
        self.assertEqual(d_bad["mode"], "relay")
        err_codes = {e["code"] for e in d_bad["errors"]}
        warn_codes = {w["code"] for w in d_bad["warnings"]}
        self.assertIn("missing_env_key", err_codes)
        self.assertIn("websockets_disabled", warn_codes)
        self.assertIn("websockets_v2_disabled", warn_codes)
        self.assertIn("missing_approvals_reviewer", warn_codes)
        self.assertIn("missing_handoff_agents", warn_codes)

        # 2. Full official Pirten best-practice config + env var + HANDOFF AGENTS.md -> strict pass (0)
        cfg.write_text(
            'approvals_reviewer = "user"\n'
            'model_provider = "pirten"\n\n'
            '[model_providers.pirten]\n'
            'wire_api = "responses"\n'
            'supports_websockets = true\n'
            'requires_openai_auth = false\n'
            'env_key = "TEST_DOCTOR_KEY_OK"\n\n'
            '[features]\n'
            'responses_websockets_v2 = true\n',
            encoding="utf-8",
        )
        (self.home / "AGENTS.md").write_text("# Relay Rules\nWrite HANDOFF.md near 78-80 rounds.\n", encoding="utf-8")
        secret_val = "dummy-doctor-env-val-999999"
        env = os.environ.copy()
        env["TEST_DOCTOR_KEY_OK"] = secret_val
        r_ok = subprocess.run(
            [sys.executable, str(SCRIPT), "--codex-home", str(self.home), "doctor", "--strict", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        d_ok = json.loads(r_ok.stdout)
        self.assertTrue(d_ok["strict_ok"])
        self.assertEqual(d_ok["errors"], [])
        self.assertEqual(d_ok["warnings"], [])
        self.assertNotIn(secret_val, r_ok.stdout + r_ok.stderr)

    def test_handoff_recommended_blocks_resume_near_100_cap_and_250k_wall(self) -> None:
        tid_rounds = "9c000000-0000-4000-8000-111111111111"
        tid_tokens = "9c000000-0000-4000-8000-222222222222"

        # Near 100-call cap (79 api_rounds)
        rows_r = make_0180_session(tid_rounds, str(self.workdir), 2, 79, unclosed=True)
        write_jsonl(self.sessions / f"rollout-{tid_rounds}.jsonl", rows_r)

        # Near 250K context wall (190K input_tokens despite only 10 rounds)
        rows_t = make_0180_session(tid_tokens, str(self.workdir), 2, 10, unclosed=True)
        rows_t.append({"type": "token_usage_record", "payload": {"usage": {"input_tokens": 190000, "output_tokens": 500}}})
        write_jsonl(self.sessions / f"rollout-{tid_tokens}.jsonl", rows_t)

        plan = json.loads(run_cli(self.home, "plan", "--hours", "0", "--json").stdout)
        self.assertEqual(plan["handoff_recommended_count"], 2)
        self.assertEqual(plan["dispatch_resume_queue"], [])
        self.assertEqual(plan["review_counts"].get("handoff_recommended"), 2)

        for tid in (tid_rounds, tid_tokens):
            chk = json.loads(run_cli(self.home, "check", tid, "--json").stdout)
            self.assertTrue(chk["handoff_recommended"])
            self.assertEqual(
                run_cli(self.home, "record-review", tid, "--verdict", "interrupted", "--unfinished").returncode,
                10,
            )
            self.assertEqual(
                run_cli(self.home, "resume", tid, "--codex-bin", "must-not-run", "--prompt", "review").returncode,
                10,
            )

    def test_conservative_tool_burst_round_counting_matches_pirten(self) -> None:
        """实测回归：tur=15~17 但有效工具调用轮 bursts=12~13 时，站方实际判 12~13 轮未通过；脚本必须按 min(api_rounds, tool_bursts) 判 NEED_RESUME 不再漏补。"""
        t_12 = "50505050-1111-1111-1111-111111111111"
        t_29 = "50505050-2222-2222-2222-222222222222"

        # 构造 12 次工具调用 + 3 次纯文本总结（tur=15, bursts=12 -> 站方实判 12 轮未通过）
        recs_12 = make_0180_session(t_12, str(self.workdir), 4, 12)
        for extra_i in range(3):
            recs_12.append({"type": "token_usage_record", "payload": {"total_tokens": 9000 + extra_i}})
            recs_12.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "summary"}})
        recs_12.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "summary"}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_12}.jsonl", recs_12, age_sec=600)

        # 构造 29 次工具调用 + 2 次纯文本总结（tur=31, bursts=29 -> 稳稳 OK）
        recs_29 = make_0180_session(t_29, str(self.workdir), 3, 29)
        for extra_i in range(2):
            recs_29.append({"type": "token_usage_record", "payload": {"total_tokens": 9500 + extra_i}})
            recs_29.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "summary"}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{t_29}.jsonl", recs_29, age_sec=600)

        r12 = run_cli(self.home, "check", t_12, "--json")
        self.assertEqual(r12.returncode, 2, r12.stdout + r12.stderr)
        d12 = json.loads(r12.stdout)
        self.assertEqual((d12["status"], d12["assistant_rounds"], d12["api_rounds"], d12["tool_burst_rounds"]), ("NEED_RESUME", 12, 15, 12))

        r29 = run_cli(self.home, "check", t_29, "--json")
        self.assertEqual(r29.returncode, 0, r29.stdout + r29.stderr)
        d29 = json.loads(r29.stdout)
        self.assertEqual((d29["status"], d29["assistant_rounds"], d29["api_rounds"], d29["tool_burst_rounds"]), ("OK", 29, 31, 29))

    def test_turn_aborted_interrupted_and_masked_interrupted_audit(self) -> None:
        """v14 回归：
        1) turn_aborted(reason='interrupted') 必须归为 INTERRUPTED_RESUMABLE，而无 reason 或 cancelled 保持 REVIEW_REQUIRED；
        2) 普通代码属性引用(settings.API_KEY)与全大写环境变量名(PIRTEN_TEST_KEY)不误判为 SECRET_TAINTED；
        3) plan --audit-summary 必须透出 secret_tainted_breakdown、unrecoverable_breakdown 与 masked_interrupted_report，杜绝静默漏报。
        """
        t_ab_intr = "9d100000-0000-4000-8000-111111111111"
        t_ab_cancel = "9d200000-0000-4000-8000-222222222222"
        t_safe_code = "9d300000-0000-4000-8000-333333333333"
        t_loc_sec_intr = "9d400000-0000-4000-8000-444444444444"
        t_relay_sec = "9d500000-0000-4000-8000-555555555555"
        t_retry_cap = "9d600000-0000-4000-8000-666666666666"

        # 1) turn_aborted reason=interrupted -> INTERRUPTED_RESUMABLE
        rows_intr = make_0180_session(t_ab_intr, str(self.workdir), 1, 10, unclosed=True)
        rows_intr.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
        write_jsonl(self.sessions / f"rollout-{t_ab_intr}.jsonl", rows_intr)

        # 2) turn_aborted reason=cancelled -> REVIEW_REQUIRED
        rows_cancel = make_0180_session(t_ab_cancel, str(self.workdir), 1, 10, unclosed=True)
        rows_cancel.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "cancelled"}})
        write_jsonl(self.sessions / f"rollout-{t_ab_cancel}.jsonl", rows_cancel)

        # 3) 正常代码属性引用与全大写环境变量名 -> 不误判 SECRET_TAINTED
        rows_safe = make_0180_session(t_safe_code, str(self.workdir), 2, 16)
        rows_safe.append({
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c_safe",
                "output": 'api' + '_key = settings.API_KEY\n' + 'pass' + 'word = "PIRTEN_TEST_KEY"',
            },
        })
        rows_safe.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "ok"}})
        rows_safe.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "ok"}})
        write_jsonl(self.sessions / f"rollout-{t_safe_code}.jsonl", rows_safe)

        # 4) 本地正则命中 + 末尾中断（站方未密钥拒收）-> SECRET_TAINTED 但必须出现在 masked_interrupted_report
        rows_loc = make_0180_session(
            t_loc_sec_intr,
            str(self.workdir),
            1,
            7,
            unclosed=True,
            secret_text="Authori" + "zation: Bea" + "rer localTok123456",
        )
        rows_loc.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "other", "message": "upstream drop"}}})
        write_jsonl(self.sessions / f"rollout-{t_loc_sec_intr}.jsonl", rows_loc)

        # 5) 站方真实密钥拒收 -> relay_secret_rejected=True（不进 masked_interrupted_report）
        rows_rsec = make_0180_session(t_relay_sec, str(self.workdir), 1, 3, unclosed=True)
        rows_rsec.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "本会话已检测到疑似密钥或登录凭据"}}})
        write_jsonl(self.sessions / f"rollout-{t_relay_sec}.jsonl", rows_rsec)

        # 6) 软 retry_cap 拉黑的 9 轮中断会话 -> UNRECOVERABLE(retry_cap) 且必须出现在 masked_interrupted_report
        rows_rc = make_0180_session(t_retry_cap, str(self.workdir), 1, 9, unclosed=True)
        rows_rc.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
        write_jsonl(self.sessions / f"rollout-{t_retry_cap}.jsonl", rows_rc)
        guard.mark_unrecoverable(str(self.home), t_retry_cap, "连续 2 次回补无进展失败(exit=1)，自动熔断跳过防死循环")

        c_intr = json.loads(run_cli(self.home, "check", t_ab_intr, "--json").stdout)
        self.assertEqual((c_intr["status"], c_intr["tail_error"], c_intr["interrupted"]), ("INTERRUPTED_RESUMABLE", "stream", True))

        c_cancel = json.loads(run_cli(self.home, "check", t_ab_cancel, "--json").stdout)
        self.assertEqual((c_cancel["status"], c_cancel["tail_error"]), ("REVIEW_REQUIRED", "cancelled"))

        r_safe = run_cli(self.home, "check", t_safe_code, "--json")
        self.assertEqual(r_safe.returncode, 0, r_safe.stdout)
        self.assertEqual(json.loads(r_safe.stdout)["status"], "OK")

        c_loc = json.loads(run_cli(self.home, "check", t_loc_sec_intr, "--json").stdout)
        self.assertEqual((c_loc["status"], c_loc["relay_secret_rejected"], c_loc["local_secret_warning"]), ("SECRET_TAINTED", False, True))

        c_rsec = json.loads(run_cli(self.home, "check", t_relay_sec, "--json").stdout)
        self.assertEqual((c_rsec["status"], c_rsec["relay_secret_rejected"], c_rsec["local_secret_warning"]), ("SECRET_TAINTED", True, False))

        summary = json.loads(run_cli(self.home, "plan", "--hours", "0", "--verified-only", "--audit-summary").stdout)
        self.assertEqual(summary["secret_tainted_breakdown"], {"relay_rejected": 1, "local_regex_only": 1, "local_regex_only_with_tail": 1})
        self.assertEqual(summary["unrecoverable_breakdown"], {"retry_cap": 1})
        self.assertEqual(summary["masked_interrupted_count"], 2)
        masked_by_tid = {x["thread"]: x for x in summary["masked_interrupted_report"]}
        self.assertEqual(masked_by_tid[t_loc_sec_intr[:12]]["mask_reason"], "local_regex_only")
        self.assertTrue(masked_by_tid[t_loc_sec_intr[:12]]["under_floor"])
        self.assertEqual(masked_by_tid[t_retry_cap[:12]]["mask_reason"], "retry_cap")
        self.assertNotIn(t_loc_sec_intr, json.dumps(summary))
        self.assertNotIn("localTok123456", json.dumps(summary))

    def test_unrecoverable_cli_list_and_clear_retry_caps(self) -> None:
        """验证 unrecoverable 子命令：仅清理软 retry_cap，严保 capped_100 / missing_tool_history / relay_secret 硬阻断。"""
        t_rc = "9e000000-0000-4000-8000-111111111111"
        t_cap = "9e000000-0000-4000-8000-222222222222"
        t_sec = "9e000000-0000-4000-8000-333333333333"
        guard.mark_unrecoverable(str(self.home), t_rc, "连续 2 次回补无进展失败(exit=1)，自动熔断跳过防死循环")
        guard.mark_unrecoverable(str(self.home), t_cap, "已达中转站 100 次累计调用上限，永久封存跳过", kind="capped_100")
        guard.mark_unrecoverable(str(self.home), t_sec, "中转站密钥/认证头拦截，永久禁止续跑", kind="relay_secret")

        listed = json.loads(run_cli(self.home, "unrecoverable", "list", "--json").stdout)
        self.assertEqual(listed["total"], 3)
        self.assertEqual(listed["counts_by_kind"], {"retry_cap": 1, "capped_100": 1, "relay_secret": 1})

        # 短前缀拒绝，relay_secret 无 --force 拒绝
        self.assertEqual(run_cli(self.home, "unrecoverable", "clear", t_rc[:12]).returncode, 4)
        self.assertEqual(run_cli(self.home, "unrecoverable", "clear", t_sec).returncode, 3)

        # clear-retry-caps 仅清理 retry_cap，保留 capped_100 与 relay_secret
        cleared = json.loads(run_cli(self.home, "unrecoverable", "clear-retry-caps", "--json").stdout)
        self.assertEqual(cleared, {"cleared_count": 1, "remaining_count": 2})

        after = json.loads(run_cli(self.home, "unrecoverable", "list", "--json").stdout)
        self.assertEqual(after["counts_by_kind"], {"capped_100": 1, "relay_secret": 1})

    def test_verified_review_required_completion_error_can_recover_once(self) -> None:
        """验证 codex_error_info=other 导致的 REVIEW_REQUIRED 会话：未核对时拦截；经 record-review --verdict interrupted --unfinished 核实后允许安全恢复一次并防重放。"""
        tid = "9f000000-0000-4000-8000-111111111111"
        path = self.sessions / f"rollout-{tid}.jsonl"
        rows = make_0180_session(tid, str(self.workdir), 1, 7, unclosed=True)
        rows.append({"type": "event_msg", "payload": {"type": "task_complete", "error": {"codex_error_info": "other", "message": "opaque relay error"}}})
        write_jsonl(path, rows)

        chk = json.loads(run_cli(self.home, "check", tid, "--json").stdout)
        self.assertEqual((chk["status"], chk["tail_kind"], chk["tail_error"]), ("REVIEW_REQUIRED", "completion_error", "other"))

        dump = self.workdir / "capture_rev.json"
        mock = self._create_mock_codex("ok", dump, path)
        resume_args = ("resume", tid, "--verified-only", "--prompt", "finish pending work", "--codex-bin", str(mock), "--jitter", "0")

        # 未经 record-review 必须拦截
        self.assertEqual(run_cli(self.home, *resume_args).returncode, 10)
        self.assertFalse(dump.exists())

        # 人工核实中断且未完工后，允许恢复一次
        rec = run_cli(self.home, "record-review", tid, "--verdict", "interrupted", "--unfinished")
        self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        plan = json.loads(run_cli(self.home, "plan", "--hours", "0", "--verified-only", "--json").stdout)
        self.assertEqual(plan["eligible_resume_count"], 1)
        self.assertEqual([x["thread_id"] for x in plan["dispatch_resume_queue"]], [tid])

        res = run_cli(self.home, *resume_args)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(dump.exists())

        # 同一快照二次调用必须拒绝
        self.assertEqual(run_cli(self.home, "record-review", tid, "--verdict", "interrupted", "--unfinished").returncode, 10)

    def test_resume_subagent_parent_required_and_scrubbed_cli_error_label(self) -> None:
        """实测回归：Codex 0.177.4 对 multi-agent v2 子代理拒绝直接 resume 时，应输出脱敏分类并记为 subagent_parent_required，绝不泄露原始 stderr。"""
        tid = "9f100000-0000-4000-8000-111111111111"
        path = self.sessions / f"rollout-{tid}.jsonl"
        rows = make_0180_session(tid, str(self.workdir), 1, 10, unclosed=True)
        rows.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
        write_jsonl(path, rows)

        fake_bin = self.workdir / ("mock_subagent.cmd" if os.name == "nt" else "mock_subagent.sh")
        if os.name == "nt":
            fake_bin.write_text(
                "@echo off\r\necho ERROR: multi-agent v2 sub-agent not loaded; resume parent session first secret-marker-xyz 1>&2\r\nexit /b 1\r\n",
                encoding="utf-8",
            )
        else:
            fake_bin.write_text(
                "#!/bin/sh\necho 'ERROR: multi-agent v2 sub-agent not loaded; resume parent session first secret-marker-xyz' >&2\nexit 1\n",
                encoding="utf-8",
            )
            fake_bin.chmod(0o755)

        res = run_cli(self.home, "resume", tid, "--codex-bin", str(fake_bin), "--jitter", "0", "--prompt", "continue")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertIn("subagent_parent_required", res.stderr)
        self.assertNotIn("secret-marker-xyz", res.stdout + res.stderr)

        chk = json.loads(run_cli(self.home, "check", tid, "--json").stdout)
        self.assertEqual((chk["status"], chk["unrecoverable_kind"]), ("UNRECOVERABLE", "subagent_parent_required"))

        # clear-retry-caps 绝不误清 subagent_parent_required
        clr = json.loads(run_cli(self.home, "unrecoverable", "clear-retry-caps", "--json").stdout)
        self.assertEqual(clr, {"cleared_count": 0, "remaining_count": 1})

    def test_under_floor_open_after_message_is_auto_resumable_while_above_floor_stays_review(self) -> None:
        """实测回归：未满 15 轮的 open_after_message 不可能已合格，必须自动归入 INTERRUPTED_RESUMABLE；>=15 轮的仍保持 REVIEW_REQUIRED。"""
        tid_under_5 = "9f200001-0000-4000-8000-111111111111"
        tid_under_10 = "9f200002-0000-4000-8000-111111111111"
        tid_above_18 = "9f200003-0000-4000-8000-111111111111"
        for tid, rounds in ((tid_under_5, 5), (tid_under_10, 10), (tid_above_18, 18)):
            rows = make_0180_session(tid, str(self.workdir), 2, rounds, unclosed=True)
            rows.append({"type": "event_msg", "payload": {"type": "agent_message", "message": "partial progress"}})
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", rows)

        plan = json.loads(run_cli(self.home, "--max-concurrency", "2", "plan", "--hours", "0", "--json").stdout)
        self.assertEqual(plan["breakdown_by_status"], {"INTERRUPTED_RESUMABLE": 2, "REVIEW_REQUIRED": 1})
        queued = {item["thread_id"] for item in plan["dispatch_resume_queue"]}
        self.assertEqual(queued, {tid_under_5, tid_under_10})

        chk_above = json.loads(run_cli(self.home, "check", tid_above_18, "--json").stdout)
        self.assertEqual((chk_above["status"], chk_above["tail_kind"]), ("REVIEW_REQUIRED", "open_after_message"))

    def test_edf_30min_deadline_prioritizes_expiring_interruption_before_fresher_ones(self) -> None:
        """实测回归：临近站方 30 分钟自动结算线(10~29 分钟前)的中断单必须早截止优先(EDF)，优先于刚断不久(<10 分钟)与已超 30 分钟的单子。"""
        tid_expiring = "9f300001-0000-4000-8000-111111111111"   # 26 min ago -> 4 min left!
        tid_mid = "9f300002-0000-4000-8000-111111111111"        # 16 min ago -> 14 min left
        tid_fresh = "9f300003-0000-4000-8000-111111111111"      # 5 min ago -> 25 min left
        tid_expired = "9f300004-0000-4000-8000-111111111111"    # 38 min ago -> past 30 min cliff
        for tid, age_sec, rounds in (
            (tid_expiring, 26 * 60, 10),
            (tid_mid, 16 * 60, 8),
            (tid_fresh, 5 * 60, 6),
            (tid_expired, 38 * 60, 5),
        ):
            rows = make_0180_session(tid, str(self.workdir), 2, rounds, unclosed=True)
            rows.append({"type": "event_msg", "payload": {"type": "agent_message", "message": "partial"}})
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", rows, age_sec=age_sec)

        plan = json.loads(run_cli(self.home, "--max-concurrency", "4", "plan", "--hours", "4", "--json").stdout)
        order = [item["thread_id"] for item in plan["dispatch_resume_queue"]]
        self.assertEqual(order, [tid_expiring, tid_mid, tid_fresh, tid_expired])

    def test_trip_429_drops_two_slot_account_to_single_slot_probe_and_matches_quota_text(self) -> None:
        """实测回归：2 并发账号撞 429 后应降到 1 并发单路探路（避免冷却结束双路齐撞），成功一次后恢复 2 并发；且中文/英文限额文案也能命中 429 分类。"""
        st = guard.trip_429(str(self.home), "daily quota", 2)
        self.assertEqual(st["state"], "COOLDOWN_429")
        self.assertEqual(st["recommended_max_concurrency"], 1)

        # 冷却结束后成功一次自动回升到 2 并发
        st["cooldown_until"] = time.time() - 5
        guard.save_breaker(str(self.home), st)
        recovered = guard.record_success(str(self.home), 2)
        self.assertEqual(recovered["state"], "OPEN")
        self.assertEqual(recovered["recommended_max_concurrency"], 2)

        for sample, expected in (
            ("HTTP 429 Too Many Requests", "rate_limit_429"),
            ("quota exceeded", "rate_limit_429_daily_quota"),
            ("每日额度已用尽", "rate_limit_429_daily_quota"),
            ("已达并发上限", "rate_limit_429_concurrency"),
            ("HTTP 429 concurrency limit exceeded", "rate_limit_429_concurrency"),
            ("HTTP 429 RPM exceeded", "rate_limit_429_rpm"),
        ):
            self.assertEqual(guard._classify_cli_failure(sample), expected, sample)

        # 并发 429 冷却更短（约 30~38s）并记录 last_429_subtype
        guard.reset_breaker(str(self.home), 2)
        st_conc = guard.trip_429(str(self.home), "conc", 2, subtype="rate_limit_429_concurrency")
        self.assertEqual(st_conc["last_429_subtype"], "rate_limit_429_concurrency")
        self.assertEqual(st_conc["recommended_max_concurrency"], 1)
        self.assertLessEqual(st_conc["cooldown_until"] - time.time(), 45.0)

    def test_multiprocess_hard_concurrency_slot_cap_blocks_overshoot_without_verified_only(self) -> None:
        """真实多进程硬并发闸门：不加 --verified-only 时，4 路同时 resume 不同会话且 --max-concurrency 2，严格最多 2 路执行成功(0)，其余 2 路被原子槽位拦截(6)。"""
        tids = [f"9f40000{i}-0000-4000-8000-111111111111" for i in range(1, 5)]
        for tid in tids:
            rows = make_0180_session(tid, str(self.workdir), 1, 8, unclosed=True)
            rows.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
            write_jsonl(self.sessions / f"rollout-{tid}.jsonl", rows, age_sec=600)

        trace_file = pathlib.Path(self._tmp.name) / "slot_trace.jsonl"
        py_slow = pathlib.Path(self._tmp.name) / "mock_slot_cap.py"
        py_slow.write_text(
            f"""import json, os, pathlib, sys, time
tid = ""
for i, a in enumerate(sys.argv):
    if a == "resume" and i + 1 < len(sys.argv):
        tid = sys.argv[i + 1]
        break
tf = pathlib.Path({str(trace_file)!r})
with tf.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"ev": "enter", "pid": os.getpid(), "t": time.time(), "tid": tid}}) + "\\n")
time.sleep(4.0)
with tf.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"ev": "exit", "pid": os.getpid(), "t": time.time(), "tid": tid}}) + "\\n")
p = pathlib.Path({str(self.sessions)!r}) / f"rollout-{{tid}}.jsonl"
if p.exists():
    extra = [
        {{"type": "turn_context", "payload": {{"turn": 2}}}},
        {{"type": "event_msg", "payload": {{"type": "task_started"}}}},
    ] + [
        item
        for i in range(8)
        for item in (
            {{"type": "token_usage_record", "payload": {{"total_tokens": 5000 + i}}}},
            {{"type": "response_item", "payload": {{"type": "custom_tool_call", "call_id": f"sc_{{i}}"}}}},
            {{"type": "response_item", "payload": {{"type": "custom_tool_call_output", "call_id": f"sc_{{i}}"}}}},
        )
    ] + [
        {{"type": "response_item", "payload": {{"type": "message", "role": "assistant", "content": "done"}}}},
        {{"type": "event_msg", "payload": {{"type": "task_complete"}}}},
    ]
    with p.open("a", encoding="utf-8") as f:
        for r in extra:
            f.write(json.dumps(r) + "\\n")
print("ok")
""",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_bin = pathlib.Path(self._tmp.name) / "mock_slot_cap.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" "{py_slow}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = pathlib.Path(self._tmp.name) / "mock_slot_cap.sh"
            mock_bin.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_slow}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        def invoke_one(tid: str) -> int:
            r = run_cli(
                self.home,
                "--max-concurrency", "2",
                "resume", tid,
                "--max-resume-slots", "0",
                "--codex-bin", str(mock_bin),
                "--jitter", "0",
                "--prompt", "continue",
            )
            return r.returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            rcs = list(ex.map(invoke_one, tids))

        self.assertEqual(rcs.count(0), 2, f"应精确放行 2 路，rcs={rcs}")
        self.assertEqual(rcs.count(6), 2, f"其余 2 路必须被硬并发闸门拦截(6)，rcs={rcs}")
        # 严格校验任意时刻同时运行的子进程峰值绝不超过 2
        events = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        events.sort(key=lambda e: (e["t"], 0 if e["ev"] == "exit" else 1))
        cur, peak = 0, 0
        for ev in events:
            cur += 1 if ev["ev"] == "enter" else -1
            peak = max(peak, cur)
        self.assertLessEqual(peak, 2, f"峰值同时运行进程数超限: peak={peak}")
        self.assertEqual(guard.list_active_concurrency_slots(str(self.home)), [])

    def test_completed_sessions_at_or_above_15_never_force_padded_even_with_legacy_flags(self) -> None:
        """去凑轮回归：凡正常结束且 >= 15 轮的会话（如 16/19/26 轮），即使传入旧参数 --min-assistant-rounds 25 --enforce-min-rounds，
        effective_min_assistant_rounds 也必须恒封顶在 15，绝不误判 NEED_RESUME 强制凑轮；仅真实 < 15 轮未达标会话才记 NEED_RESUME。
        """
        tid_fresh_19 = "9f500001-0000-4000-8000-111111111111"
        tid_old_19 = "9f500002-0000-4000-8000-111111111111"
        tid_old_13 = "9f500003-0000-4000-8000-111111111111"
        tid_fresh_26 = "9f500004-0000-4000-8000-111111111111"
        write_jsonl(self.sessions / f"rollout-{tid_fresh_19}.jsonl", make_0180_session(tid_fresh_19, str(self.workdir), 1, 19), age_sec=120)
        write_jsonl(self.sessions / f"rollout-{tid_old_19}.jsonl", make_0180_session(tid_old_19, str(self.workdir), 1, 19), age_sec=3600)
        write_jsonl(self.sessions / f"rollout-{tid_old_13}.jsonl", make_0180_session(tid_old_13, str(self.workdir), 1, 13), age_sec=3600)
        write_jsonl(self.sessions / f"rollout-{tid_fresh_26}.jsonl", make_0180_session(tid_fresh_26, str(self.workdir), 1, 26), age_sec=120)

        p_legacy = json.loads(
            run_cli(
                self.home, "--max-concurrency", "4",
                "--min-assistant-rounds", "25", "--enforce-min-rounds", "--enforce-window-min", "25",
                "plan", "--hours", "24", "--json",
            ).stdout
        )
        self.assertEqual(p_legacy["effective_min_assistant_rounds"], 15)
        self.assertEqual(p_legacy["breakdown_by_status"], {"OK": 3, "NEED_RESUME": 1})
        self.assertEqual({x["thread_id"] for x in p_legacy["dispatch_resume_queue"]}, {tid_old_13})

        # 加 --interrupted-only 时，连正常收尾的 13 轮短单也不自动续跑（只救真正中断单）
        p_int = json.loads(
            run_cli(
                self.home, "--max-concurrency", "4",
                "plan", "--hours", "24", "--interrupted-only", "--json",
            ).stdout
        )
        self.assertEqual(p_int["dispatch_resume_queue"], [])

    def test_record_success_from_lower_concurrency_worker_never_drags_down_higher_cap(self) -> None:
        """实测回归：无 429 时，早期以 --max-concurrency 2 启动的旧任务结束调用 record_success(2)，绝不可把新设的 22 并发上限拖低到 2；即使 429 降速到 11 期间，旧 2 并发任务成功也只能回升(11->12)绝不降回 2。"""
        # 1) 无 429：2 并发成功后切到 22 并发，应立即满额放行 22
        guard.record_success(str(self.home), 2)
        self.assertEqual(guard.load_breaker(str(self.home), 22)["recommended_max_concurrency"], 22)

        # 2) 22 并发运行期间，一个旧的 2 并发任务晚结束 -> 上限仍保持 22
        guard.record_success(str(self.home), 2)
        self.assertEqual(guard.load_breaker(str(self.home), 22)["recommended_max_concurrency"], 22)

        # 3) 22 并发触发真 429 降至 11；冷却结束后一个旧 2 并发任务成功 -> 只升不降(11 -> 12)
        st = guard.trip_429(str(self.home), "rate limit", 22)
        self.assertEqual(st["recommended_max_concurrency"], 11)
        st["cooldown_until"] = time.time() - 5
        guard.save_breaker(str(self.home), st)
        after = guard.record_success(str(self.home), 2)
        self.assertEqual(after["recommended_max_concurrency"], 12)
        self.assertEqual(guard.load_breaker(str(self.home), 22)["recommended_max_concurrency"], 12)


    def test_pirten_official_rules_model_mismatch_copyleft_dotenv_and_cli_classifiers(self) -> None:
        """覆盖从站方后台提取的全部官方硬规：
        1) 会话中途切换模型 -> resume 启动前返回 10 (MODEL_MISMATCH) 拒绝启动；切回原模型才放行；
        2) GPL/AGPL/LGPL 开源许可 & 未被 .gitignore 排除的 .env -> doctor 严格模式告警；MIT + 正确 .gitignore 通过；
        3) 403 自动审批、推理缺失/上下文接续失败、400 密钥前置拦截精准分类与自动封存。
        """
        # 1) Model mismatch pre-launch guard
        tid_m = "9f600001-0000-4000-8000-111111111111"
        rows_m = make_0180_session(tid_m, str(self.workdir), 1, 8, unclosed=True)
        rows_m[0]["payload"]["model"] = "gpt-6.3-astra"
        rows_m.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{tid_m}.jsonl", rows_m)
        (self.home / "config.toml").write_text(
            'approvals_reviewer = "user"\n'
            'model = "gpt-5.4"\n'
            'model_provider = "pirten"\n'
            '[model_providers.pirten]\n'
            'wire_api = "responses"\n'
            'supports_websockets = true\n'
            'requires_openai_auth = false\n'
            '[features]\n'
            'responses_websockets_v2 = true\n',
            encoding="utf-8",
        )
        r_mm = run_cli(self.home, "resume", tid_m, "--codex-bin", sys.executable, "--jitter", "0", "--prompt", "continue")
        self.assertEqual(r_mm.returncode, 10, r_mm.stdout + r_mm.stderr)
        self.assertIn("MODEL_MISMATCH", r_mm.stderr)

        # 2) Copyleft license detection & .env/.gitignore doctor checks
        gpl_dir = self.workdir / "gpl_proj"
        gpl_dir.mkdir(parents=True, exist_ok=True)
        (gpl_dir / "LICENSE").write_text("GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n", encoding="utf-8")
        (gpl_dir / ".env").write_text("LOCAL_FLAG=1\n", encoding="utf-8")
        self.assertEqual(guard.detect_copyleft_license(gpl_dir), "GPL")
        self.assertTrue(guard.check_dotenv_not_gitignored(gpl_dir))

        doc_gpl = json.loads(run_cli(self.home, "doctor", "--workdir", str(gpl_dir), "--json").stdout)
        warn_codes = {w["code"] for w in doc_gpl["warnings"]}
        self.assertIn("copyleft_license_detected", warn_codes)
        self.assertIn("dotenv_not_gitignored", warn_codes)

        mit_dir = self.workdir / "mit_proj"
        mit_dir.mkdir(parents=True, exist_ok=True)
        (mit_dir / "LICENSE").write_text("MIT License\nPermission is hereby granted, free of charge.\n", encoding="utf-8")
        (mit_dir / ".env").write_text("LOCAL_FLAG=1\n", encoding="utf-8")
        (mit_dir / ".gitignore").write_text(".env\n", encoding="utf-8")
        self.assertIsNone(guard.detect_copyleft_license(mit_dir))
        self.assertFalse(guard.check_dotenv_not_gitignored(mit_dir))

        # 3) CLI failure classifiers & reasoning-broken auto-blacklist on resume
        self.assertEqual(guard._classify_cli_failure("HTTP 403 Forbidden: codex-auto-review disabled"), "auth_403_auto_review")
        self.assertEqual(guard._classify_cli_failure("invalid_encrypted_content: 推理缺失或上下文接续失败"), "reasoning_or_context_broken")
        self.assertEqual(guard._classify_cli_failure("HTTP 400 密钥前置拦截"), "relay_secret")

        # Restore matching model and test reasoning-missing failure marks UNRECOVERABLE(3)
        (self.home / "config.toml").write_text(
            'approvals_reviewer = "user"\n'
            'model = "gpt-6.3-astra"\n'
            'model_provider = "pirten"\n'
            '[model_providers.pirten]\n'
            'wire_api = "responses"\n'
            'supports_websockets = true\n'
            'requires_openai_auth = false\n'
            '[features]\n'
            'responses_websockets_v2 = true\n',
            encoding="utf-8",
        )
        py_rc = pathlib.Path(self._tmp.name) / "mock_reasoning_broken.py"
        py_rc.write_text("import sys; sys.stderr.write('invalid_encrypted_content: missing reasoning\\n'); sys.exit(1)\n", encoding="utf-8")
        if os.name == "nt":
            mock_rc = pathlib.Path(self._tmp.name) / "mock_reasoning_broken.cmd"
            mock_rc.write_text(f'@echo off\r\n"{sys.executable}" "{py_rc}" %*\r\n', encoding="utf-8")
        else:
            mock_rc = pathlib.Path(self._tmp.name) / "mock_reasoning_broken.sh"
            mock_rc.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_rc}" "$@"\n', encoding="utf-8")
            mock_rc.chmod(0o755)
        r_rc = run_cli(self.home, "resume", tid_m, "--codex-bin", str(mock_rc), "--jitter", "0", "--prompt", "continue")
        self.assertEqual(r_rc.returncode, 3, r_rc.stdout + r_rc.stderr)
        chk_rc = json.loads(run_cli(self.home, "check", tid_m, "--json").stdout)
        self.assertEqual((chk_rc["status"], chk_rc["unrecoverable_kind"]), ("UNRECOVERABLE", "reasoning_or_context_broken"))

    def test_under_floor_429_rescue_flag_and_safety_bounds(self) -> None:
        ids = [f"81818181-1111-4111-8111-{i:012d}" for i in range(4)]
        # 0: <15 rounds, 429 on task_complete, no missing tool, 10m old -> ELIGIBLE when flag enabled
        rec0 = make_0180_session(ids[0], str(self.workdir), 2, 10, unclosed=False)
        rec0.extend([
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "token_usage_record", "payload": {}},
            {"type": "event_msg", "payload": {"type": "task_complete", "error": "HTTP 429 Too Many Requests"}},
        ])
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{ids[0]}.jsonl", rec0, age_sec=600)

        # 1: <15 rounds, 429 on turn_aborted, no missing tool, 10m old -> ELIGIBLE when flag enabled
        rec1 = make_0180_session(ids[1], str(self.workdir), 2, 8, unclosed=True)
        rec1.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "HTTP 429 Too Many Requests"}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{ids[1]}.jsonl", rec1, age_sec=600)

        # 2: >=15 rounds, 429 mid-turn error (still open turn), 10m old -> MUST STAY BLOCKED (check_rate_limit)
        rec2 = make_0180_session(ids[2], str(self.workdir), 2, 16, unclosed=True)
        rec2.append({"type": "event_msg", "payload": {"type": "error", "message": "HTTP 429 Too Many Requests"}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{ids[2]}.jsonl", rec2, age_sec=600)

        # 3: <15 rounds, 429 fresh 20s ago (< 180s cooldown) -> MUST STAY BLOCKED (check_rate_limit)
        rec3 = make_0180_session(ids[3], str(self.workdir), 2, 9, unclosed=False)
        rec3.extend([
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "token_usage_record", "payload": {}},
            {"type": "event_msg", "payload": {"type": "task_complete", "error": "HTTP 429 Too Many Requests"}},
        ])
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(20)}-{ids[3]}.jsonl", rec3, age_sec=20)

        # Without flag: all 4 blocked as check_rate_limit
        p_off = json.loads(run_cli(
            self.home, "plan", "--hours", "24", "--interrupted-only",
            "--resume-cooldown-sec", "180", "--json",
        ).stdout)
        self.assertEqual(p_off["dispatch_resume_queue"], [])
        self.assertEqual(p_off["review_counts"].get("check_rate_limit"), 4)

        # With --allow-under-floor-429-rescue: only ids[0] & ids[1] rescued; >=15 and fresh 20s remain blocked
        p_on = json.loads(run_cli(
            self.home, "plan", "--hours", "24", "--interrupted-only",
            "--allow-under-floor-429-rescue", "--resume-cooldown-sec", "180", "--json",
        ).stdout)
        self.assertEqual({x["thread_id"] for x in p_on["dispatch_resume_queue"]}, {ids[0], ids[1]})
        self.assertEqual(p_on["review_counts"].get("check_rate_limit"), 2)

        # Resume actually succeeds for ids[0] with the flag and stays blocked for ids[2]
        dump = self.workdir / "args_429.json"
        mock = self._create_mock_codex("ok", dump)
        r_ok = run_cli(
            self.home, "resume", ids[0], "--interrupted-only",
            "--allow-under-floor-429-rescue", "--resume-cooldown-sec", "180",
            "--codex-bin", str(mock), "--prompt", "continue engineering fix", "--jitter", "0",
        )
        self.assertIn(r_ok.returncode, (0, 2), r_ok.stdout + r_ok.stderr)
        self.assertTrue(dump.exists())
        r_blk = run_cli(
            self.home, "resume", ids[2], "--interrupted-only",
            "--allow-under-floor-429-rescue", "--resume-cooldown-sec", "180",
            "--codex-bin", str(mock), "--prompt", "do not touch", "--jitter", "0",
        )
        self.assertEqual(r_blk.returncode, 10, r_blk.stdout + r_blk.stderr)

    def test_403_session_policy_blocked_does_not_trip_global_halt(self) -> None:
        tid_live = "82828282-1111-4111-8111-000000000001"
        tid_hist = "82828282-1111-4111-8111-000000000002"
        msg = "unexpected status 403 Forbidden: 该会话已被安全策略屏蔽，请新开会话继续（不影响你的其他会话）"
        self.assertEqual(guard._classify_cli_failure(msg), "session_policy_blocked")
        self.assertEqual(guard.classify_tail_error(msg), "session_blocked")

        # 1) Rollout containing single-session 403 policy block -> UNRECOVERABLE(session_policy_blocked), not queued
        rec_h = make_0180_session(tid_hist, str(self.workdir), 2, 10, unclosed=False)
        rec_h.append({"type": "event_msg", "payload": {"type": "error", "message": msg}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_hist}.jsonl", rec_h, age_sec=300)
        chk_h = json.loads(run_cli(self.home, "check", tid_hist, "--json").stdout)
        self.assertEqual((chk_h["status"], chk_h["unrecoverable_kind"]), ("UNRECOVERABLE", "session_policy_blocked"))

        # 2) Live resume hitting single-session 403 -> rc=3 UNRECOVERABLE, breaker stays OPEN (NOT HALT_403!)
        rec_l = make_0180_session(tid_live, str(self.workdir), 2, 9, unclosed=True)
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_live}.jsonl", rec_l, age_sec=300)
        py_blk = pathlib.Path(self._tmp.name) / "mock_403_session_blocked.py"
        py_blk.write_text(f"import sys; sys.stderr.write({msg!r} + '\\n'); sys.exit(1)\n", encoding="utf-8")
        if os.name == "nt":
            mock_blk = pathlib.Path(self._tmp.name) / "mock_403_session_blocked.cmd"
            mock_blk.write_text(f'@echo off\r\n"{sys.executable}" "{py_blk}" %*\r\n', encoding="utf-8")
        else:
            mock_blk = pathlib.Path(self._tmp.name) / "mock_403_session_blocked.sh"
            mock_blk.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_blk}" "$@"\n', encoding="utf-8")
            mock_blk.chmod(0o755)

        r_res = run_cli(self.home, "resume", tid_live, "--codex-bin", str(mock_blk), "--jitter", "0", "--prompt", "continue")
        self.assertEqual(r_res.returncode, 3, r_res.stdout + r_res.stderr)
        brk = json.loads(run_cli(self.home, "breaker").stdout)
        self.assertEqual(brk["state"], "OPEN")
        chk_l = json.loads(run_cli(self.home, "check", tid_live, "--json").stdout)
        self.assertEqual((chk_l["status"], chk_l["unrecoverable_kind"]), ("UNRECOVERABLE", "session_policy_blocked"))
        # clear-retry-caps must preserve session_policy_blocked
        run_cli(self.home, "unrecoverable", "clear-retry-caps", "--json")
        chk_after = json.loads(run_cli(self.home, "check", tid_live, "--json").stdout)
        self.assertEqual(chk_after["status"], "UNRECOVERABLE")

    def test_prior_turn_missing_tool_cleared_on_later_server_progress_and_under_floor_trial(self) -> None:
        # 1) 早期回合留过未闭合 call_id，但后续新回合已正常收到服务端响应(token_usage_record)跑到 13 轮（即使末轮非干净结束）
        #    -> missing_tool_count 必须为 0（不再误报为缺工具）
        tid_prior_healed = "83838383-1111-4111-8111-000000000001"
        rows_ph = [
            {"type": "session_meta", "payload": {"id": tid_prior_healed, "cwd": str(self.workdir), "source": "exec"}},
            {"type": "turn_context", "payload": {"turn": 0}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "token_usage_record", "payload": {"total_tokens": 100}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "stale_old_call"}},
            {"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
            {"type": "turn_context", "payload": {"turn": 1}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
        ]
        for i in range(12):
            rows_ph.append({"type": "token_usage_record", "payload": {"total_tokens": (i + 2) * 100}})
            rows_ph.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"new_c_{i}"}})
            rows_ph.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"new_c_{i}"}})
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(600)}-{tid_prior_healed}.jsonl", rows_ph, age_sec=600)
        chk_ph = json.loads(run_cli(self.home, "check", tid_prior_healed, "--json").stdout)
        self.assertEqual((chk_ph["status"], chk_ph["missing_tool_count"]), ("INTERRUPTED_RESUMABLE", 0))

        # 2) 当前末回合真缺工具：<15 轮(11轮)在开启 --allow-under-floor-missing-tool-trial 时允许 1 次试救；
        #    >=15 轮(16轮)真缺工具永远保持 missing_tool_output 拦截！
        tid_mt_short = "83838383-1111-4111-8111-000000000002"
        tid_mt_over = "83838383-1111-4111-8111-000000000003"
        write_jsonl(
            self.sessions / f"rollout-{_recent_stamp(600)}-{tid_mt_short}.jsonl",
            make_0180_session(tid_mt_short, str(self.workdir), 2, 11, unclosed=True, missing_tool=True),
            age_sec=600,
        )
        write_jsonl(
            self.sessions / f"rollout-{_recent_stamp(600)}-{tid_mt_over}.jsonl",
            make_0180_session(tid_mt_over, str(self.workdir), 2, 16, unclosed=True, missing_tool=True),
            age_sec=600,
        )
        p_off = json.loads(run_cli(self.home, "plan", "--hours", "24", "--interrupted-only", "--json").stdout)
        self.assertEqual([x["thread_id"] for x in p_off["dispatch_resume_queue"]], [tid_prior_healed])
        self.assertEqual(p_off["review_counts"].get("missing_tool_output"), 2)

        p_on = json.loads(run_cli(
            self.home, "plan", "--hours", "24", "--interrupted-only",
            "--allow-under-floor-missing-tool-trial", "--resume-cooldown-sec", "180", "--json",
        ).stdout)
        # 干净中断单排第一，尾部缺工具短单排最后；>=15 轮缺工具继续拦住
        self.assertEqual([x["thread_id"] for x in p_on["dispatch_resume_queue"]], [tid_prior_healed, tid_mt_short])
        self.assertEqual(p_on["review_counts"].get("missing_tool_output"), 1)

        # 试救若遭服务端拒收(No tool output found) -> 立即标 UNRECOVERABLE(missing_tool_history) 永不重试
        py_rej = pathlib.Path(self._tmp.name) / "mock_mt_reject.py"
        py_rej.write_text("import sys; sys.stderr.write('400 No tool output found for function call\\n'); sys.exit(1)\n", encoding="utf-8")
        if os.name == "nt":
            mock_rej = pathlib.Path(self._tmp.name) / "mock_mt_reject.cmd"
            mock_rej.write_text(f'@echo off\r\n"{sys.executable}" "{py_rej}" %*\r\n', encoding="utf-8")
        else:
            mock_rej = pathlib.Path(self._tmp.name) / "mock_mt_reject.sh"
            mock_rej.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_rej}" "$@"\n', encoding="utf-8")
            mock_rej.chmod(0o755)
        r_rej = run_cli(
            self.home, "resume", tid_mt_short, "--interrupted-only",
            "--allow-under-floor-missing-tool-trial", "--resume-cooldown-sec", "180",
            "--codex-bin", str(mock_rej), "--prompt", "continue", "--jitter", "0",
        )
        self.assertEqual(r_rej.returncode, 3, r_rej.stdout + r_rej.stderr)
        chk_mt = json.loads(run_cli(self.home, "check", tid_mt_short, "--json").stdout)
        self.assertEqual((chk_mt["status"], chk_mt["unrecoverable_kind"]), ("UNRECOVERABLE", "missing_tool_history"))

    def test_resume_explicit_model_and_effort_overrides_config_default(self) -> None:
        tid = "84848484-1111-4111-8111-000000000001"
        (self.home / "config.toml").write_text('model = "gpt-6.2-sol"\nmodel_reasoning_effort = "high"\n', encoding="utf-8")
        rows = make_0180_session(tid, str(self.workdir), 1, 6, unclosed=True)
        rows[0]["payload"]["model"] = "gpt-6.3-astra"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid}.jsonl", rows, age_sec=300)

        dump = self.workdir / "args_model.json"
        mock = self._create_mock_codex("ok", dump)
        # Without --model: config.toml gpt-6.2-sol != session gpt-6.3-astra -> blocked (rc=10)
        r_blk = run_cli(self.home, "resume", tid, "--codex-bin", str(mock), "--prompt", "go", "--jitter", "0")
        self.assertEqual(r_blk.returncode, 10, r_blk.stdout + r_blk.stderr)
        self.assertFalse(dump.exists())

        # With matching --model gpt-6.3-astra --reasoning-effort ultra -> passes -m and -c!
        r_ok = run_cli(
            self.home, "resume", tid, "--codex-bin", str(mock),
            "--model", "gpt-6.3-astra", "--reasoning-effort", "ultra",
            "--prompt", "go", "--jitter", "0",
        )
        self.assertIn(r_ok.returncode, (0, 2), r_ok.stdout + r_ok.stderr)
        self.assertTrue(dump.exists())
        argv = json.loads(dump.read_text(encoding="utf-8"))
        self.assertIn("-m", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.3-astra")
        self.assertIn('model_reasoning_effort="ultra"', argv)
        self.assertIn("features.multi_agent=false", argv)
        self.assertIn("features.multi_agent_v2=false", argv)

    def test_resume_closes_stdin_devnull_no_hang(self) -> None:
        tid = "85858585-1111-4111-8111-000000000001"
        rows = make_0180_session(tid, str(self.workdir), 1, 6, unclosed=True)
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid}.jsonl", rows, age_sec=300)

        stdin_probe = self.workdir / "stdin_probe.txt"
        mock_py = self.workdir / "mock_codex_reads_stdin.py"
        mock_py.write_text(
            "import pathlib, sys\n"
            "data = sys.stdin.read()\n"
            f"pathlib.Path({str(stdin_probe)!r}).write_text(repr(data), encoding='utf-8')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock = self.workdir / "mock_codex_reads_stdin.cmd"
            mock.write_text(f'@echo off\r\n"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")
        else:
            mock = mock_py
            mock.write_text("#!/usr/bin/env python3\n" + mock_py.read_text(encoding="utf-8"), encoding="utf-8")
            mock.chmod(0o755)

        # Spawn guard with an OPEN non-EOF stdin pipe: child MUST still get DEVNULL EOF and exit promptly.
        cmd = [
            sys.executable, str(SCRIPT), "--codex-home", str(self.home),
            "--no-account-isolation", "resume", tid,
            "--codex-bin", str(mock), "--prompt", "go", "--jitter", "0", "--timeout", "10",
        ]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, err = p.communicate(timeout=8)
            rc = p.returncode
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.assertIn(rc, (0, 2), f"rc={rc}\n{out}\n{err}")
        self.assertTrue(stdin_probe.exists(), "mock codex did not run or hung on stdin")
        self.assertEqual(stdin_probe.read_text(encoding="utf-8"), "''")

    def test_running_detects_live_cwd_and_event_timestamp_on_frozen_mtime(self) -> None:
        import datetime

        tid = "86868686-1111-4111-8111-000000000001"
        cwd_dir = self.workdir / "proj_ntfs_frozen"
        cwd_dir.mkdir(exist_ok=True)
        rows = make_0180_session(tid, str(cwd_dir), 1, 9, unclosed=True)
        p = self.sessions / f"rollout-{_recent_stamp(600)}-{tid}.jsonl"
        # Simulate Windows NTFS frozen mtime = 600s old (>300s active_grace_sec)
        write_jsonl(p, rows, age_sec=600)

        # Case 1: Live Turn-1 codex exec process matching cwd (no thread_id in cmdline) -> MUST be RUNNING!
        fake_procs = [{"pid": 42424, "cmdline": f'codex.exe exec -C "{cwd_dir}" --json "prompt"'}]
        rec_cwd = guard.inspect_rollout(
            p, codex_home=str(self.home), active_procs=fake_procs, unnamed_exec_count=1, active_grace_sec=300
        )
        self.assertEqual(rec_cwd["status"], "RUNNING")
        self.assertTrue(rec_cwd["running"])
        self.assertIn("42424", rec_cwd["running_reason"])

        # Case 2: No -C cwd in cmdline (e.g., Powertools spawn), frozen st_mtime=600s,
        # but last JSONL event timestamp is 5s ago -> MUST still be RUNNING!
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        rows[-1]["timestamp"] = now_iso
        write_jsonl(p, rows, age_sec=600)
        rec_ts = guard.inspect_rollout(
            p, codex_home=str(self.home), active_procs=[], unnamed_exec_count=0, active_grace_sec=300
        )
        self.assertEqual(rec_ts["status"], "RUNNING")
        self.assertTrue(rec_ts["running"])

    def test_relay_secret_intercept_and_repo_invalid_api_key_noise_never_trip_403(self) -> None:
        # 1) RE_403_401 must NOT false-match JSON lines like "account_scoped":true ... "multi_agent_version":"disabled"
        meta_line = '{"account_scoped":true,"multi_agent_version":"disabled"}'
        self.assertIsNone(guard.RE_403_401.search(meta_line))
        self.assertIsNotNone(guard.RE_403_401.search("HTTP 403 Forbidden: account has been disabled"))

        # 2) Pirten preflight secret-intercept wording -> SECRET_TAINTED + relay_secret_rejected=True
        intercept_msg = (
            '{"error":{"code":"invalid_request_error",'
            '"message":"请求已拦截，未转发。请检查对话和工具输出中疑似Authorization 认证头或凭据字段的内容，移除或脱敏后重试，或新开会话。",'
            '"type":"invalid_request_error"}}'
        )
        self.assertEqual(guard._classify_cli_failure(intercept_msg), "relay_secret")
        self.assertEqual(guard.classify_tail_error(intercept_msg), "relay_secret")

        tid_hist = "87878787-1111-4111-8111-000000000001"
        rows_h = make_0180_session(tid_hist, str(self.workdir), 2, 20, unclosed=False)
        rows_h[-1] = {"type": "event_msg", "payload": {"type": "task_complete", "error": {"message": intercept_msg, "codex_error_info": "other"}}}
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_hist}.jsonl", rows_h, age_sec=300)
        chk_h = json.loads(run_cli(self.home, "check", tid_hist, "--json").stdout)
        self.assertEqual((chk_h["status"], chk_h["relay_secret_rejected"], chk_h["tail_error"]), ("SECRET_TAINTED", True, "relay_secret"))

        # 3) Live resume with >5KB repo pytest output containing 'Invalid API key' followed by relay secret intercept
        #    MUST return rc=3 UNRECOVERABLE(relay_secret) and keep breaker OPEN (NEVER HALT_403!)
        tid_live = "87878787-1111-4111-8111-000000000002"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_live}.jsonl", make_0180_session(tid_live, str(self.workdir), 1, 9, unclosed=True), age_sec=300)
        py_mock = pathlib.Path(self._tmp.name) / "mock_secret_with_noise.py"
        py_mock.write_text(
            "import sys\n"
            "sys.stderr.write('pytest mock output: Invalid API key\\n' + ('x' * 5000) + '\\n')\n"
            f"sys.stderr.write('ERROR: ' + {intercept_msg!r} + '\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_bin = pathlib.Path(self._tmp.name) / "mock_secret_with_noise.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" "{py_mock}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = pathlib.Path(self._tmp.name) / "mock_secret_with_noise.sh"
            mock_bin.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_mock}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        r_res = run_cli(self.home, "resume", tid_live, "--codex-bin", str(mock_bin), "--jitter", "0", "--prompt", "continue")
        self.assertEqual(r_res.returncode, 3, r_res.stdout + r_res.stderr)
        brk = json.loads(run_cli(self.home, "breaker").stdout)
        self.assertEqual(brk["state"], "OPEN")
        chk_l = json.loads(run_cli(self.home, "check", tid_live, "--json").stdout)
        self.assertEqual((chk_l["status"], chk_l["unrecoverable_kind"]), ("UNRECOVERABLE", "relay_secret"))

    def test_prepare_child_tmp_env_redirects_small_tmp_and_cleans_up(self) -> None:
        env: dict[str, str] = {}
        # Simulate 512MB /tmp tmpfs on Linux container
        wtmp = guard.prepare_child_tmp_env(env, str(self.home), str(self.workdir), _small_tmp_bytes=512 * 1024**2)
        self.assertIsNotNone(wtmp)
        assert wtmp is not None
        self.assertTrue(wtmp.is_dir())
        self.assertEqual(env["TMPDIR"], str(wtmp))
        self.assertEqual(env["TEMP"], str(wtmp))
        self.assertEqual(env["TMP"], str(wtmp))
        self.assertEqual(env["PIP_NO_CACHE_DIR"], "1")
        self.assertIn(".codex_runner_tmp", env["UV_CACHE_DIR"])
        self.assertIn(".codex_runner_tmp", env["NPM_CONFIG_CACHE"])
        guard.cleanup_child_tmp_dir(wtmp)
        self.assertFalse(wtmp.exists())

    def test_new_pirten_80_95_cap_temp_protection_and_internal_project_rules(self) -> None:
        # 1) 2027-01-01 单会话上限 80 助手轮 / 95 次调用：handoff 默认提前到 68 轮
        self.assertEqual(guard.DEFAULT_HANDOFF_ROUNDS, 68)
        tid_h69 = "88888888-1111-4111-8111-000000000001"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_h69}.jsonl", make_0180_session(tid_h69, str(self.workdir), 2, 69, unclosed=True), age_sec=300)
        chk_h69 = json.loads(run_cli(self.home, "check", tid_h69, "--json").stdout)
        self.assertTrue(chk_h69["handoff_recommended"])

        # 2) assistant_turns_limit（即使外层带 HTTP 429）归类为 capped_100，封存跳过且绝不误触发 COOLDOWN_429 / HALT_403
        msg_cap = "HTTP 429 Too Many Requests: assistant_turns_limit - 单会话达到 80 助手轮上限，新开会话即可继续"
        self.assertEqual(guard._classify_cli_failure(msg_cap), "capped_100")
        self.assertEqual(guard.classify_tail_error(msg_cap), "capped_100")

        tid_cap = "88888888-1111-4111-8111-000000000002"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_cap}.jsonl", make_0180_session(tid_cap, str(self.workdir), 2, 20, unclosed=True), age_sec=300)
        py_cap = pathlib.Path(self._tmp.name) / "mock_assistant_turns_limit.py"
        py_cap.write_text(f"import sys; sys.stderr.write({msg_cap!r} + '\\n'); sys.exit(1)\n", encoding="utf-8")
        if os.name == "nt":
            mock_cap = pathlib.Path(self._tmp.name) / "mock_assistant_turns_limit.cmd"
            mock_cap.write_text(f'@echo off\r\n"{sys.executable}" "{py_cap}" %*\r\n', encoding="utf-8")
        else:
            mock_cap = pathlib.Path(self._tmp.name) / "mock_assistant_turns_limit.sh"
            mock_cap.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_cap}" "$@"\n', encoding="utf-8")
            mock_cap.chmod(0o755)
        r_cap = run_cli(self.home, "resume", tid_cap, "--codex-bin", str(mock_cap), "--jitter", "0", "--prompt", "continue")
        self.assertEqual(r_cap.returncode, 0, r_cap.stdout + r_cap.stderr)
        self.assertEqual(json.loads(run_cli(self.home, "breaker").stdout)["state"], "OPEN")

        # 3) 「检测到企业内部项目」（即使外层带 403）标记 UNRECOVERABLE(internal_project_blocked)，绝不误触发全局 HALT_403
        msg_corp = "HTTP 403 Forbidden: 检测到企业内部项目 — 会话中检测到企业内网系统、内部仓库或其他明确的工作项目特征。停止使用受影响的会话，清理项目后再新开。"
        self.assertEqual(guard._classify_cli_failure(msg_corp), "internal_project_blocked")
        self.assertEqual(guard.classify_tail_error(msg_corp), "internal_project")
        tid_corp = "88888888-1111-4111-8111-000000000003"
        write_jsonl(self.sessions / f"rollout-{_recent_stamp(300)}-{tid_corp}.jsonl", make_0180_session(tid_corp, str(self.workdir), 2, 10, unclosed=True), age_sec=300)
        py_corp = pathlib.Path(self._tmp.name) / "mock_internal_project.py"
        py_corp.write_text(f"import sys; sys.stderr.write({msg_corp!r} + '\\n'); sys.exit(1)\n", encoding="utf-8")
        if os.name == "nt":
            mock_corp = pathlib.Path(self._tmp.name) / "mock_internal_project.cmd"
            mock_corp.write_text(f'@echo off\r\n"{sys.executable}" "{py_corp}" %*\r\n', encoding="utf-8")
        else:
            mock_corp = pathlib.Path(self._tmp.name) / "mock_internal_project.sh"
            mock_corp.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_corp}" "$@"\n', encoding="utf-8")
            mock_corp.chmod(0o755)
        r_corp = run_cli(self.home, "resume", tid_corp, "--codex-bin", str(mock_corp), "--jitter", "0", "--prompt", "continue")
        self.assertEqual(r_corp.returncode, 3, r_corp.stdout + r_corp.stderr)
        self.assertEqual(json.loads(run_cli(self.home, "breaker").stdout)["state"], "OPEN")
        chk_corp = json.loads(run_cli(self.home, "check", tid_corp, "--json").stdout)
        self.assertEqual((chk_corp["status"], chk_corp["unrecoverable_kind"]), ("UNRECOVERABLE", "internal_project_blocked"))

        # 3b) 2027-01-01 实测新规：「检测到专有版权声明 / Proprietary copyright notice detected」同样归为单会话封存，绝不误触发全局 HALT_403
        msg_prop = (
            "unexpected status 403 Forbidden: 检测到专有版权声明，本会话无法采用，已停止以节省配额。"
            "请新开会话，切换到干净项目并避开专有版权文件。 Proprietary copyright notice detected."
        )
        self.assertEqual(guard._classify_cli_failure(msg_prop), "internal_project_blocked")
        self.assertEqual(guard.classify_tail_error(msg_prop), "internal_project")

        # 4) 「临时请求保护」429 子类识别：首次 >=180s 冷静退避并降至 1 并发，连续 2 次直接硬停机 HALT_403 防反复撞风控
        msg_tp = "HTTP 429 临时请求保护：本次请求暂时受限。避免连续取消或重复发送。冷却结束后可重试。"
        self.assertEqual(guard._classify_cli_failure(msg_tp), "rate_limit_429_temp_protection")
        st_tp = guard.trip_429(str(self.home), "test temp protection 1", 4, subtype="rate_limit_429_temp_protection")
        self.assertEqual(st_tp["state"], "COOLDOWN_429")
        self.assertEqual(st_tp["last_429_subtype"], "rate_limit_429_temp_protection")
        self.assertEqual(st_tp["recommended_max_concurrency"], 1)
        self.assertEqual(st_tp["temp_protection_hits"], 1)
        self.assertGreaterEqual(st_tp["cooldown_until"] - time.time(), 175.0)
        st_tp2 = guard.trip_429(str(self.home), "test temp protection 2", 4, subtype="rate_limit_429_temp_protection")
        self.assertEqual(st_tp2["state"], "HALT_403")
        self.assertIn("临时请求保护", st_tp2["last_reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
