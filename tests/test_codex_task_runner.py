#!/usr/bin/env python3
"""Offline unit tests for scripts/codex_task_runner.py (zero network, zero quota)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RUNNER_SCRIPT = SCRIPTS_DIR / "codex_task_runner.py"
sys.path.insert(0, str(SCRIPTS_DIR))

import codex_relay_guard as guard  # noqa: E402
import codex_task_runner as runner  # noqa: E402


def run_runner(codex_home: pathlib.Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", str(RUNNER_SCRIPT), "--codex-home", str(codex_home), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )


def write_jsonl(path: pathlib.Path, records: list[dict], age_sec: int = 600) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    ts = time.time() - age_sec
    os.utime(path, (ts, ts))
    return path


def make_interrupted_session(tid: str, cwd: str, rounds: int = 10) -> list[dict]:
    rows: list[dict] = [
        {"type": "session_meta", "payload": {"id": tid, "cwd": cwd, "source": "exec"}},
        {"type": "turn_context", "payload": {"turn": 0}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
    ]
    for i in range(rounds):
        rows.append({"type": "token_usage_record", "payload": {"total_tokens": (i + 1) * 100}})
        rows.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"c_{i}"}})
        rows.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"c_{i}"}})
    rows.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
    return rows


class TestCodexTaskRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.home = self.root / "codex_home"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.proj = self.root / "project"
        self.proj.mkdir(parents=True, exist_ok=True)
        self.capture_dir = self.root / "captures"
        self.capture_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_mock_codex(self, mode: str = "ok", sleep_sec: float = 0.0) -> pathlib.Path:
        py = self.root / f"mock_codex_{mode}.py"
        code = (
            "import json, os, pathlib, sys, time\n"
            f"cap_dir = pathlib.Path({str(self.capture_dir)!r})\n"
            f"mode = {mode!r}\n"
            f"sleep_sec = {sleep_sec!r}\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    sys.exit(0)\n"
            "if sleep_sec > 0:\n"
            "    time.sleep(sleep_sec)\n"
            "rec = {'args': args, 'codex_home': os.environ.get('CODEX_HOME', ''), 'time': time.time()}\n"
            "idx = len(list(cap_dir.glob('cap_*.json')))\n"
            "(cap_dir / f'cap_{idx}_{int(time.time()*1000)}.json').write_text(json.dumps(rec, ensure_ascii=False), encoding='utf-8')\n"
            "if mode == '429':\n"
            "    print('HTTP 429 Too Many Requests', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "if mode == '403':\n"
            "    print('HTTP 403 Forbidden', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "if 'resume' in args:\n"
            "    tid = args[args.index('resume') + 1]\n"
            f"    sdir = pathlib.Path({str(self.sessions)!r})\n"
            "    p = sdir / f'rollout-{tid}.jsonl'\n"
            "    if p.exists():\n"
            "        with p.open('a', encoding='utf-8') as fh:\n"
            "            fh.write(json.dumps({'type': 'turn_context', 'payload': {'turn': 2}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}}) + '\\n')\n"
            "            for i in range(15):\n"
            "                fh.write(json.dumps({'type': 'token_usage_record', 'payload': {'total_tokens': 5000 + i}}) + '\\n')\n"
            "                fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': f'r_{i}'}}) + '\\n')\n"
            "                fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': f'r_{i}'}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 'done'}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'done'}}) + '\\n')\n"
            "print('ok')\n"
            "sys.exit(0)\n"
        )
        py.write_text(code, encoding="utf-8")
        if os.name == "nt":
            wrapper = self.root / f"mock_codex_{mode}.cmd"
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" -B "{py}" %*\r\n', encoding="utf-8")
            return wrapper
        wrapper = self.root / f"mock_codex_{mode}.sh"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{py}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        return wrapper

    def _wait_workers_done(self, expected_count: int, timeout: float = 15.0, codex_home: pathlib.Path | None = None) -> list[dict]:
        target_home = str(codex_home or self.home)
        deadline = time.time() + timeout
        while time.time() < deadline:
            workers = runner.reconcile_workers(target_home)
            finished = [w for w in workers if w.get("status") in ("done", "failed")]
            if len(finished) >= expected_count:
                return workers
            time.sleep(0.15)
        return runner.reconcile_workers(target_home)

    def test_validate_blocks_secrets_duplicates_and_missing_cwd(self) -> None:
        fake_tok = "Authori" + "zation: Bea" + "rer testTok987654"
        manifest = self.root / "tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "task-ok-1", "cwd": str(self.proj), "prompt": "完善 parser 模块异常处理并补充完整单元测试验收。"},
                        {"id": "task-ok-1", "cwd": str(self.proj), "prompt": "重复 ID 的另一条任务描述应该被拦截。"},
                        {"id": "task-dup-content", "cwd": str(self.proj), "prompt": "完善 parser 模块异常处理并补充完整单元测试验收。"},
                        {"id": "task-secret", "cwd": str(self.proj), "prompt": f"调试接口并附带头 {fake_tok} 进行测试。"},
                        {"id": "task-bad-cwd", "cwd": str(self.root / "nope_dir"), "prompt": "在不存在的目录上执行重构并运行全部测试。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = run_runner(self.home, "validate", "--tasks", str(manifest), "--json")
        self.assertEqual(res.returncode, 2)
        data = json.loads(res.stdout)
        self.assertEqual(data["valid_ids"], ["task-ok-1"])
        codes = {iss["code"] for iss in data["issues"]}
        self.assertEqual(codes, {"duplicate_task_id", "duplicate_task_content", "prompt_secret_blocked", "cwd_not_found"})
        self.assertNotIn("testTok987654", res.stdout + res.stderr)

    def test_tick_prioritizes_resumes_over_new_tasks_and_respects_slot_cap(self) -> None:
        # 1 active lock + 2 clean interrupted threads + 3 pending new tasks, cap=4, max_resume_slots=2
        t_busy = "aaaa0001-0000-4000-8000-111111111111"
        t_r1 = "aaaa0002-0000-4000-8000-111111111111"
        t_r2 = "aaaa0003-0000-4000-8000-111111111111"
        write_jsonl(self.sessions / f"rollout-{t_busy}.jsonl", make_interrupted_session(t_busy, str(self.proj), 8), age_sec=600)
        write_jsonl(self.sessions / f"rollout-{t_r1}.jsonl", make_interrupted_session(t_r1, str(self.proj), 11), age_sec=180)
        write_jsonl(self.sessions / f"rollout-{t_r2}.jsonl", make_interrupted_session(t_r2, str(self.proj), 10), age_sec=300)
        ok, _ = guard.acquire_thread_lock(str(self.home), t_busy)
        self.assertTrue(ok)

        manifest = self.root / "tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "new-1", "cwd": str(self.proj), "prompt": "为模块一补全状态机边界测试与类型检查并验证通过。"},
                        {"id": "new-2", "cwd": str(self.proj), "prompt": "为模块二补全重试与超时边界测试并运行完整回归。"},
                        {"id": "new-3", "cwd": str(self.proj), "prompt": "为模块三优化索引查询逻辑并补充性能与功能单测。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mock_ok = self._create_mock_codex("ok")

        # Tick 1: occupied=1 (already holds 1 resume lock), free=3, max_resume_slots=2 -> 1 more resume (newest t_r1) + 2 new tasks (strictly <= 4)
        r1 = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--hours", "24",
            "--interrupted-only", "--max-resume-slots", "2",
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["occupied_before_tick"], 1)
        self.assertEqual(d1["free_slots_before_tick"], 3)
        self.assertEqual([x["thread"] for x in d1["dispatched_resumes"]], [t_r1[:12]])
        self.assertEqual([x["id"] for x in d1["dispatched_new_tasks"]], ["new-1", "new-2"])

        workers = self._wait_workers_done(3)
        self.assertEqual(sum(1 for w in workers if w.get("status") == "done"), 3, workers)

        # Verify new tasks receive the clean original prompt verbatim (zero robotic template suffix or round targets)
        caps = [json.loads(p.read_text(encoding="utf-8")) for p in self.capture_dir.glob("cap_*.json")]
        new_caps = [c for c in caps if "resume" not in c["args"]]
        self.assertEqual(len(new_caps), 2)
        sent_prompts = {c["args"][-1] for c in new_caps}
        self.assertEqual(
            sent_prompts,
            {
                "为模块一补全状态机边界测试与类型检查并验证通过。",
                "为模块二补全重试与超时边界测试并运行完整回归。",
            },
        )
        for ptxt in sent_prompts:
            self.assertNotIn("执行规范（自动附加）", ptxt)
            self.assertNotIn("35-45", ptxt)
            self.assertNotIn("安全冗余", ptxt)

        # Tick 2: done tasks & completed t_r1 are NOT re-dispatched; remaining t_r2 and new-3 launch
        r2 = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--hours", "24",
            "--interrupted-only", "--max-resume-slots", "2",
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertEqual([x["thread"] for x in d2["dispatched_resumes"]], [t_r2[:12]])
        self.assertEqual([x["id"] for x in d2["dispatched_new_tasks"]], ["new-3"])
        self._wait_workers_done(5)

    def test_pause_and_rescue_only_block_new_tasks_without_killing(self) -> None:
        manifest = self.root / "tasks.json"
        manifest.write_text(
            json.dumps({"tasks": [{"id": "new-a", "cwd": str(self.proj), "prompt": "实现配置校验器并补充完整测试。"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        mock_ok = self._create_mock_codex("ok")

        # Rescue-only blocks new tasks even when not paused
        r_res = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--rescue-only",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r_res.returncode, 0)
        dr = json.loads(r_res.stdout)
        self.assertEqual(dr["dispatched_new_tasks"], [])
        self.assertEqual(dr["new_task_block_reason"], "rescue_only")

        # Pause blocks new tasks, resume-dispatch restores
        self.assertEqual(run_runner(self.home, "pause", "--reason", "switch_project", "--json").returncode, 0)
        r_p = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest),
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
        )
        dp = json.loads(r_p.stdout)
        self.assertEqual(dp["dispatched_new_tasks"], [])
        self.assertEqual(dp["new_task_block_reason"], "paused")

        self.assertEqual(run_runner(self.home, "resume-dispatch", "--json").returncode, 0)
        r_go = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--dry-run", "--json",
        )
        self.assertEqual([x["id"] for x in json.loads(r_go.stdout)["dispatched_new_tasks"]], ["new-a"])

    def test_shared_429_403_breaker_and_missing_env_gate(self) -> None:
        (self.home / "config.toml").write_text(
            'model_provider = "pirten"\n[model_providers.pirten]\nenv_key = "TEST_RUNNER_REQ_KEY"\n',
            encoding="utf-8",
        )
        manifest = self.root / "tasks.json"
        manifest.write_text(
            json.dumps({"tasks": [{"id": "new-429", "cwd": str(self.proj), "prompt": "补充缓存失效边界逻辑并运行回归测试。"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        mock_429 = self._create_mock_codex("429")

        # Missing env_key refuses launch with exit 9
        r_env = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--codex-bin", str(mock_429), "--json",
        )
        self.assertEqual(r_env.returncode, 9)

        # With env_key present, new task runs and trips shared 429 breaker (and does not burn retry budget)
        r_run = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_429), "--json",
            extra_env={"TEST_RUNNER_REQ_KEY": "present_placeholder_only"},
        )
        self.assertEqual(r_run.returncode, 0, r_run.stdout + r_run.stderr)
        workers = self._wait_workers_done(1)
        self.assertEqual(workers[0]["error_kind"], "rate_limit_429")
        self.assertEqual(workers[0]["attempts"], 0)

        # Next tick immediately respects shared COOLDOWN_429 (exit 7)
        r_cd = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--codex-bin", str(mock_429), "--json",
            extra_env={"TEST_RUNNER_REQ_KEY": "present_placeholder_only"},
        )
        self.assertEqual(r_cd.returncode, 7)

        # Reset breaker and verify 403 trips HALT_403 (exit 8)
        guard.reset_breaker(str(self.home), 4)
        mock_403 = self._create_mock_codex("403")
        r_run403 = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_403), "--json",
            extra_env={"TEST_RUNNER_REQ_KEY": "present_placeholder_only"},
        )
        self.assertEqual(r_run403.returncode, 0)
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if guard.load_breaker(str(self.home), 4)["state"] == "HALT_403":
                break
            time.sleep(0.1)
        self.assertEqual(guard.load_breaker(str(self.home), 4)["state"], "HALT_403")
        r_halt = run_runner(
            self.home, "--max-concurrency", "4",
            "tick", "--tasks", str(manifest), "--codex-bin", str(mock_403), "--json",
            extra_env={"TEST_RUNNER_REQ_KEY": "present_placeholder_only"},
        )
        self.assertEqual(r_halt.returncode, 8)

    def test_double_tick_while_worker_running_does_not_overdispatch(self) -> None:
        manifest = self.root / "tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "slow-1", "cwd": str(self.proj), "prompt": "实现异步任务队列监控模块并编写完整集成测试。"},
                        {"id": "slow-2", "cwd": str(self.proj), "prompt": "实现配置热加载校验模块并编写完整单元测试。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mock_slow = self._create_mock_codex("ok", sleep_sec=4.0)

        r1 = run_runner(
            self.home, "--max-concurrency", "1",
            "tick", "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_slow), "--json",
        )
        self.assertEqual(r1.returncode, 0)
        self.assertEqual([x["id"] for x in json.loads(r1.stdout)["dispatched_new_tasks"]], ["slow-1"])

        # Immediate second tick while slow-1 is running must see 0 free slots and launch nothing
        r2 = run_runner(
            self.home, "--max-concurrency", "1",
            "tick", "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_slow), "--json",
        )
        self.assertEqual(r2.returncode, 0)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["free_slots_before_tick"], 0)
        self.assertEqual(d2["dispatched_new_tasks"], [])

        # Status reflects live occupied slot cleanly
        st = json.loads(run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json").stdout)
        self.assertGreaterEqual(st["occupied_total_slots"], 1)
        self.assertEqual(st["manifest"]["pending_count"], 1)

        self._wait_workers_done(1, timeout=15.0)

    def _write_clean_relay_config(self, env_key: str = "TEST_ACCT_KEY") -> None:
        (self.home / "config.toml").write_text(
            'approvals_reviewer = "user"\n'
            'model_provider = "pirten"\n'
            '[model_providers.pirten]\n'
            'wire_api = "responses"\n'
            'supports_websockets = true\n'
            'requires_openai_auth = false\n'
            'base_url = "https://relay.example.test/v1"\n'
            f'env_key = "{env_key}"\n'
            '[features]\n'
            'responses_websockets_v2 = true\n',
            encoding="utf-8",
        )
        (self.home / "AGENTS.md").write_text(
            "# Rules\n接近 78 轮写入 HANDOFF.md 交接，严禁 pkill。\n",
            encoding="utf-8",
        )

    def test_auto_isolate_on_key_swap_isolates_sessions_breaker_and_dedups_tasks(self) -> None:
        self._write_clean_relay_config("TEST_ACCT_KEY")
        # Sensitive auth.json in Account A must NEVER be copied into Account B
        (self.home / "auth.json").write_text('{"note": "do_not_copy_me"}', encoding="utf-8")

        t_old = "bbbb0001-0000-4000-8000-222222222222"
        write_jsonl(self.sessions / f"rollout-{t_old}.jsonl", make_interrupted_session(t_old, str(self.proj), 9), age_sec=600)

        manifest = self.root / "tasks_multi.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "task-a-done", "cwd": str(self.proj), "prompt": "在项目里完善模块 A 校验逻辑并补充单元测试验收。"},
                        {"id": "task-b-retry", "cwd": str(self.proj), "prompt": "在项目里完善模块 B 边界处理并运行完整回归测试。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mock_ok = self._create_mock_codex("ok")
        mock_429 = self._create_mock_codex("429")
        env_a = {"TEST_ACCT_KEY": "alpha_account_val"}
        env_b = {"TEST_ACCT_KEY": "beta_account_val"}

        # 1) Account A binds as primary and finishes task-a-done (using --verified-only so t_old stays waiting)
        r_a1 = run_runner(
            self.home, "--max-concurrency", "2",
            "tick", "--tasks", str(manifest), "--verified-only", "--max-launch-per-tick", "1",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
            extra_env=env_a,
        )
        self.assertEqual(r_a1.returncode, 0, r_a1.stdout + r_a1.stderr)
        da1 = json.loads(r_a1.stdout)
        self.assertFalse(da1["account"]["isolated"])
        self.assertEqual([x["id"] for x in da1["dispatched_new_tasks"]], ["task-a-done"])
        self._wait_workers_done(1, codex_home=self.home)

        # 2) Account A attempts task-b-retry and hits 429 -> Account A enters COOLDOWN_429
        r_a2 = run_runner(
            self.home, "--max-concurrency", "2",
            "tick", "--tasks", str(manifest), "--verified-only",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_429), "--json",
            extra_env=env_a,
        )
        self.assertEqual(r_a2.returncode, 0, r_a2.stdout + r_a2.stderr)
        self._wait_workers_done(2, codex_home=self.home)
        self.assertEqual(guard.load_breaker(str(self.home), 2)["state"], "COOLDOWN_429")

        # 3) User swaps ONLY the env var to Account B and runs the EXACT same tick command (even without --verified-only!)
        r_b = run_runner(
            self.home, "--max-concurrency", "2",
            "tick", "--tasks", str(manifest), "--hours", "24", "--max-resume-slots", "2",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
            extra_env=env_b,
        )
        self.assertEqual(r_b.returncode, 0, r_b.stdout + r_b.stderr)
        db = json.loads(r_b.stdout)
        self.assertTrue(db["account"]["isolated"])
        self.assertTrue(db["account"]["created"])
        self.assertTrue(db["account"]["switched"])
        self.assertEqual(db["breaker_state"], "OPEN")
        # Account B MUST NOT touch Account A's interrupted session!
        self.assertEqual(db["dispatched_resumes"], [])
        # Account B skips task-a-done (done on A) and seamlessly picks up task-b-retry (failed 429 on A)!
        self.assertEqual([x["id"] for x in db["dispatched_new_tasks"]], ["task-b-retry"])

        iso_b = pathlib.Path(db["account"]["effective_home"])
        self.assertTrue((iso_b / "config.toml").is_file())
        self.assertTrue((iso_b / "AGENTS.md").is_file())
        self.assertFalse((iso_b / "auth.json").exists())
        self.assertEqual(list((iso_b / "sessions").rglob("*.jsonl")), [])
        self._wait_workers_done(1, codex_home=iso_b)

        # Verify spawned codex for task-b-retry received isolated CODEX_HOME
        caps = [json.loads(p.read_text(encoding="utf-8")) for p in self.capture_dir.glob("cap_*.json")]
        b_caps = [c for c in caps if pathlib.Path(c["codex_home"]).resolve() == iso_b.resolve()]
        self.assertEqual(len(b_caps), 1)

        # Account A was auto-paused on switch (never killed)
        ctrl_a = runner.load_control(str(self.home))
        self.assertTrue(ctrl_a["paused"])
        self.assertTrue(ctrl_a["auto_paused_on_switch"])

        # 4) Switching BACK to Account A restores Account A's home, clears switch-pause, and sees t_old intact!
        guard.reset_breaker(str(self.home), 2)
        r_back = run_runner(
            self.home, "--max-concurrency", "2",
            "tick", "--tasks", str(manifest), "--hours", "24", "--interrupted-only", "--max-resume-slots", "2",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
            extra_env=env_a,
        )
        self.assertEqual(r_back.returncode, 0, r_back.stdout + r_back.stderr)
        d_back = json.loads(r_back.stdout)
        self.assertFalse(d_back["account"]["isolated"])
        self.assertTrue(d_back["account"]["switched"])
        self.assertFalse(d_back["paused"])
        self.assertEqual([x["thread"] for x in d_back["dispatched_resumes"]], [t_old[:12]])
        # Both tasks already completed across A+B -> 0 pending new tasks
        self.assertEqual(d_back["dispatched_new_tasks"], [])
        self._wait_workers_done(3, codex_home=self.home)

        # 5) Zero secret leakage in registry or outputs
        reg_text = guard.account_registry_path(self.home).read_text(encoding="utf-8")
        for blob in (reg_text, r_a1.stdout, r_b.stdout, r_back.stdout):
            self.assertNotIn("alpha_account_val", blob)
            self.assertNotIn("beta_account_val", blob)
            self.assertEqual(guard.detect_secret_hits(blob), 0)

    def test_switch_account_preserves_legacy_primary_when_sessions_already_exist(self) -> None:
        self._write_clean_relay_config("TEST_ACCT_KEY")
        t_legacy = "cccc0001-0000-4000-8000-333333333333"
        write_jsonl(self.sessions / f"rollout-{t_legacy}.jsonl", make_interrupted_session(t_legacy, str(self.proj), 8), age_sec=600)

        # Even before accounts was ever initialized, switch-account preserves legacy sessions in base_home!
        res = run_runner(
            self.home, "switch-account", "--label", "acc2", "--json",
            extra_env={"TEST_ACCT_KEY": "brand_new_account_val"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["doctor_strict_ok"])
        self.assertEqual(data["killed_processes"], 0)
        self.assertTrue(data["account"]["isolated"])
        self.assertTrue(data["account"]["created"])
        self.assertEqual(data["account"]["previous_account_id"], "legacy_primary")

        # Accounts listing shows both legacy_primary (with 1 session) and acc2 (with 0 sessions)
        acc_list = json.loads(
            run_runner(self.home, "accounts", "--json", extra_env={"TEST_ACCT_KEY": "brand_new_account_val"}).stdout
        )
        by_label = {a["label"]: a for a in acc_list["accounts"]}
        self.assertEqual(by_label["legacy_primary"]["session_files_count"], 1)
        self.assertTrue(by_label["legacy_primary"]["paused"])
        self.assertEqual(by_label["acc2"]["session_files_count"], 0)
        self.assertTrue(by_label["acc2"]["is_active"])

    def test_switch_account_alt_env_key_and_direct_guard_isolation(self) -> None:
        self._write_clean_relay_config("TEST_ACCT_KEY")
        t_a = "dddd0001-0000-4000-8000-444444444444"
        write_jsonl(self.sessions / f"rollout-{t_a}.jsonl", make_interrupted_session(t_a, str(self.proj), 7), age_sec=600)

        # Bind primary A first
        r_bind = run_runner(self.home, "accounts", "--bind-primary", "--json", extra_env={"TEST_ACCT_KEY": "primary_val_a"})
        self.assertEqual(r_bind.returncode, 0, r_bind.stdout + r_bind.stderr)

        # Missing alt env_key returns exit 9
        r_miss = run_runner(self.home, "switch-account", "--env-key", "ALT_ACCT_KEY", "--label", "backup", "--json")
        self.assertEqual(r_miss.returncode, 9)

        # Providing ALT_ACCT_KEY creates isolated config pointing to ALT_ACCT_KEY while leaving base config untouched
        r_sw = run_runner(
            self.home, "switch-account", "--env-key", "ALT_ACCT_KEY", "--label", "backup", "--json",
            extra_env={"ALT_ACCT_KEY": "backup_val_b"},
        )
        self.assertEqual(r_sw.returncode, 0, r_sw.stdout + r_sw.stderr)
        dsw = json.loads(r_sw.stdout)
        iso_cfg = (pathlib.Path(dsw["account"]["effective_home"]) / "config.toml").read_text(encoding="utf-8")
        base_cfg = (self.home / "config.toml").read_text(encoding="utf-8")
        self.assertIn('env_key = "ALT_ACCT_KEY"', iso_cfg)
        self.assertIn('env_key = "TEST_ACCT_KEY"', base_cfg)

        # Calling status with ONLY ALT_ACCT_KEY set automatically resolves to backup
        r_st = run_runner(self.home, "status", "--json", extra_env={"ALT_ACCT_KEY": "backup_val_b"})
        self.assertEqual(r_st.returncode, 0, r_st.stdout + r_st.stderr)
        self.assertEqual(json.loads(r_st.stdout)["account"]["label"], "backup")

        # Calling codex_relay_guard.py directly with a DIFFERENT key NEVER leaks Account A's sessions
        guard_script = SCRIPTS_DIR / "codex_relay_guard.py"
        env_guard = os.environ.copy()
        env_guard["TEST_ACCT_KEY"] = "unregistered_third_val"
        r_guard = subprocess.run(
            [sys.executable, "-B", str(guard_script), "--codex-home", str(self.home), "plan", "--hours", "24", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env_guard, timeout=20,
        )
        self.assertEqual(r_guard.returncode, 0, r_guard.stdout + r_guard.stderr)
        self.assertEqual(json.loads(r_guard.stdout)["scanned_total_sessions"], 0)

    def test_manual_pause_preserved_across_account_switch_back(self) -> None:
        self._write_clean_relay_config("TEST_ACCT_KEY")
        env_a = {"TEST_ACCT_KEY": "acct_one_val"}
        env_b = {"TEST_ACCT_KEY": "acct_two_val"}

        self.assertEqual(run_runner(self.home, "accounts", "--bind-primary", "--json", extra_env=env_a).returncode, 0)
        self.assertEqual(run_runner(self.home, "pause", "--reason", "manual_hold", "--json", extra_env=env_a).returncode, 0)
        mock_ok = self._create_mock_codex("ok")
        # Switch to B, then back to A via tick -> A's manual pause MUST stay respected
        self.assertEqual(run_runner(self.home, "switch-account", "--label", "b", "--json", extra_env=env_b).returncode, 0)
        r_back = run_runner(self.home, "tick", "--codex-bin", str(mock_ok), "--json", extra_env=env_a)
        self.assertEqual(r_back.returncode, 0, r_back.stdout + r_back.stderr)
        self.assertTrue(json.loads(r_back.stdout)["paused"])

    def test_resume_worker_records_rate_limit_429_error_kind_and_drops_to_one_slot(self) -> None:
        """回补 worker 撞 429 退出时必须显式写入 error_kind=rate_limit_429，并把 2 并发账号推荐并发降至 1 路探路。"""
        tid = "eeee0001-0000-4000-8000-555555555555"
        write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_interrupted_session(tid, str(self.proj), 8), age_sec=600)
        mock_429 = self._create_mock_codex("429")

        r = run_runner(
            self.home, "--max-concurrency", "2", "tick",
            "--rescue-only", "--hours", "24", "--max-resume-slots", "2",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_429), "--json",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._wait_workers_done(1, codex_home=self.home)

        workers = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in (self.home / "relay_guard" / "runner_workers").glob("resume_*.json")
        ]
        self.assertEqual(len(workers), 1)
        self.assertEqual((workers[0]["status"], workers[0]["exit_code"], workers[0]["error_kind"]), ("failed", 7, "rate_limit_429"))
        brk = guard.load_breaker(str(self.home), 2)
        self.assertEqual((brk["state"], brk["recommended_max_concurrency"]), ("COOLDOWN_429", 1))

    def test_switch_account_bind_to_preserves_primary_sessions_on_key_rotation(self) -> None:
        """同账号换新 Key 时，switch-account --bind-to primary 必须绑回原主号目录，不建空目录，且能直接扫描并回补原主号中断单。"""
        self._write_clean_relay_config("TEST_ACCT_KEY")
        tid = "eeee0002-0000-4000-8000-555555555555"
        write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_interrupted_session(tid, str(self.proj), 8), age_sec=600)
        env_key1 = {"TEST_ACCT_KEY": "primary_key_v1_val"}
        env_key2 = {"TEST_ACCT_KEY": "primary_key_v2_rotated_val"}

        self.assertEqual(run_runner(self.home, "accounts", "--bind-primary", "--json", extra_env=env_key1).returncode, 0)
        r_rebind = run_runner(self.home, "switch-account", "--bind-to", "primary", "--json", extra_env=env_key2)
        self.assertEqual(r_rebind.returncode, 0, r_rebind.stdout + r_rebind.stderr)
        dre = json.loads(r_rebind.stdout)
        self.assertTrue(dre["ok"])
        self.assertTrue(dre["rebound"])
        self.assertFalse(dre["account"]["isolated"])
        self.assertEqual(pathlib.Path(dre["account"]["effective_home"]).resolve(), self.home.resolve())
        self.assertEqual(dre["killed_processes"], 0)

        # 用新 Key 跑 dry-run tick 必须直接看到原主号中断单（绝不空目录）
        r_tick = run_runner(
            self.home, "--max-concurrency", "2", "tick",
            "--rescue-only", "--hours", "24", "--dry-run", "--json",
            extra_env=env_key2,
        )
        self.assertEqual(r_tick.returncode, 0, r_tick.stdout + r_tick.stderr)
        dt = json.loads(r_tick.stdout)
        self.assertEqual(dt["resume_queue_available"], 1)
        self.assertEqual(len(dt["dispatched_resumes"]), 1)

        # 换回旧 Key 依然指向同一原主号目录
        r_old = run_runner(self.home, "status", "--json", extra_env=env_key1)
        self.assertEqual(r_old.returncode, 0, r_old.stdout + r_old.stderr)
        self.assertEqual(pathlib.Path(json.loads(r_old.stdout)["account"]["effective_home"]).resolve(), self.home.resolve())

    def test_new_worker_hard_slot_cap_and_concurrency_429_subtype(self) -> None:
        """即使绕过 tick 直接拉起新任务 worker，硬槽位满时也必须拒绝启动 codex 且不扣尝试次数；并发 429 需透传具体子类型。"""
        s1, _ = guard.acquire_concurrency_slot(str(self.home), 2, kind="new", label="held1")
        s2, _ = guard.acquire_concurrency_slot(str(self.home), 2, kind="new", label="held2")
        self.assertIsNotNone(s1)
        self.assertIsNotNone(s2)
        try:
            mock_ok = self._create_mock_codex("ok")
            wpath = self.home / "relay_guard" / "runner_workers" / "direct_blocked.json"
            pfile = self.home / "relay_guard" / "runner_prompts" / "direct_blocked.txt"
            wpath.parent.mkdir(parents=True, exist_ok=True)
            pfile.parent.mkdir(parents=True, exist_ok=True)
            pfile.write_text("implement and test module cleanly", encoding="utf-8")
            wpath.write_text(json.dumps({"kind": "new", "id": "direct-1", "status": "starting", "attempts": 1}), encoding="utf-8")

            r_blk = run_runner(
                self.home, "--max-concurrency", "2", "_run-new-worker",
                "--worker-file", str(wpath), "--prompt-file", str(pfile),
                "--cwd", str(self.proj), "--codex-bin", str(mock_ok), "--delay", "0",
            )
            self.assertEqual(r_blk.returncode, 0, r_blk.stdout + r_blk.stderr)
            rec = json.loads(wpath.read_text(encoding="utf-8"))
            self.assertEqual((rec["status"], rec["exit_code"], rec["error_kind"], rec["attempts"]), ("failed", 6, "skipped_concurrency_cap", 0))
        finally:
            guard.release_concurrency_slot(s1)
            guard.release_concurrency_slot(s2)

        # 验证并发 429 子类型穿透到 breaker 与 resume worker
        tid = "eeee0003-0000-4000-8000-555555555555"
        write_jsonl(self.sessions / f"rollout-{tid}.jsonl", make_interrupted_session(tid, str(self.proj), 8), age_sec=600)
        py_conc = pathlib.Path(self._tmp.name) / "mock_conc429.py"
        py_conc.write_text("import sys; sys.stderr.write('HTTP 429 concurrency limit exceeded\\n'); sys.exit(1)\n", encoding="utf-8")
        if os.name == "nt":
            mock_conc = pathlib.Path(self._tmp.name) / "mock_conc429.cmd"
            mock_conc.write_text(f'@echo off\r\n"{sys.executable}" "{py_conc}" %*\r\n', encoding="utf-8")
        else:
            mock_conc = pathlib.Path(self._tmp.name) / "mock_conc429.sh"
            mock_conc.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_conc}" "$@"\n', encoding="utf-8")
            mock_conc.chmod(0o755)

        r = run_runner(
            self.home, "--max-concurrency", "2", "tick",
            "--rescue-only", "--hours", "24", "--max-resume-slots", "2",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_conc), "--json",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._wait_workers_done(2, codex_home=self.home)
        rworkers = [json.loads(p.read_text(encoding="utf-8")) for p in (self.home / "relay_guard" / "runner_workers").glob("resume_*.json")]
        self.assertEqual(rworkers[0]["error_kind"], "rate_limit_429_concurrency")
        self.assertEqual(guard.load_breaker(str(self.home), 2)["last_429_subtype"], "rate_limit_429_concurrency")

    def test_watch_single_instance_and_env_file_reload(self) -> None:
        """内置 watch 子命令：支持安全重载 --env-file（不泄露明文），且单实例锁防重复启动。"""
        self._write_clean_relay_config("TEST_WATCH_KEY")
        env_file = pathlib.Path(self._tmp.name) / "secret.env"
        env_file.write_text('export TEST_WATCH_KEY="watch_secret_val_999"\n', encoding="utf-8")

        r_w = run_runner(
            self.home, "--max-concurrency", "2", "watch",
            "--env-file", str(env_file), "--interval", "1", "--max-iterations", "1",
            "--dry-run", "--json",
        )
        self.assertEqual(r_w.returncode, 0, r_w.stdout + r_w.stderr)
        self.assertNotIn("watch_secret_val_999", r_w.stdout + r_w.stderr)
        data = json.loads(r_w.stdout)
        self.assertTrue(data["account"]["account_id"].startswith("acct_"))

        # 模拟已有存活 watch 锁时，二次拉起必须返回 already_running=true 且退出 0
        ok, _ = runner._acquire_watch_lock(str(self.home))
        self.assertTrue(ok)
        try:
            r_dup = run_runner(
                self.home, "--max-concurrency", "2", "watch",
                "--interval", "1", "--max-iterations", "1", "--dry-run", "--json",
            )
            self.assertEqual(r_dup.returncode, 0, r_dup.stdout + r_dup.stderr)
            self.assertTrue(json.loads(r_dup.stdout)["already_running"])
        finally:
            runner._release_watch_lock(str(self.home))

    def test_runner_never_pads_closed_sessions_and_only_rescues_genuinely_interrupted(self) -> None:
        """新鲜短单安全回补与去凑轮回归：
        1) 任何已正常结束且 >= 15 轮的会话（如 18/28 轮）绝不回补凑轮；
        2) 超过 25 分钟结算窗口的老旧 < 15 轮正常收尾短会话绝不挖坟重跑（closed_short_expired）；
        3) 缺工具历史（missing_tool_count > 0）即使开启短单回补也绝不放行；
        4) 最近 25 分钟内刚正常收尾且严格 < 15 轮的新鲜短会话（12 轮）默认自动拾取，并发送自然工程深化跟进提示（非“刚才连接中断”、零凑轮词）；
        5) 显式传入 --interrupted-only 时严格只救断流会话。
        """
        tid_closed_18 = "eeee0004-0000-4000-8000-555555555555"
        tid_closed_u1_28 = "eeee0006-0000-4000-8000-555555555555"
        tid_closed_12_fresh = "eeee0005-0000-4000-8000-555555555555"
        tid_closed_12_old = "eeee0008-0000-4000-8000-555555555555"
        tid_missing_tool = "eeee0009-0000-4000-8000-555555555555"
        tid_interrupted_11 = "eeee0007-0000-4000-8000-555555555555"

        def make_closed_session(tid: str, user_turns: int, rounds: int) -> list[dict]:
            rows: list[dict] = [
                {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.proj), "source": "exec"}},
            ]
            for ut in range(user_turns):
                rows.append({"type": "turn_context", "payload": {"turn": ut}})
            rows.append({"type": "event_msg", "payload": {"type": "task_started"}})
            for i in range(rounds):
                rows.append({"type": "token_usage_record", "payload": {"total_tokens": (i + 1) * 100}})
                rows.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"c_{i}"}})
                rows.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"c_{i}"}})
            rows.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "done"}})
            rows.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}})
            return rows

        def make_missing_tool_interrupted(tid: str, rounds: int = 9) -> list[dict]:
            rows = make_interrupted_session(tid, str(self.proj), rounds)
            rows.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "dangling_call"}})
            return rows

        tid_missing_tool_over = "eeee0010-0000-4000-8000-555555555555"
        write_jsonl(self.sessions / f"rollout-{tid_closed_18}.jsonl", make_closed_session(tid_closed_18, 2, 18), age_sec=120)
        write_jsonl(self.sessions / f"rollout-{tid_closed_u1_28}.jsonl", make_closed_session(tid_closed_u1_28, 1, 28), age_sec=120)
        write_jsonl(self.sessions / f"rollout-{tid_closed_12_fresh}.jsonl", make_closed_session(tid_closed_12_fresh, 1, 12), age_sec=120)
        write_jsonl(self.sessions / f"rollout-{tid_closed_12_old}.jsonl", make_closed_session(tid_closed_12_old, 1, 12), age_sec=2400)
        write_jsonl(self.sessions / f"rollout-{tid_missing_tool}.jsonl", make_missing_tool_interrupted(tid_missing_tool, 9), age_sec=240)
        write_jsonl(self.sessions / f"rollout-{tid_missing_tool_over}.jsonl", make_missing_tool_interrupted(tid_missing_tool_over, 16), age_sec=240)
        write_jsonl(self.sessions / f"rollout-{tid_interrupted_11}.jsonl", make_interrupted_session(tid_interrupted_11, str(self.proj), 11), age_sec=120)
        mock_ok = self._create_mock_codex("ok")

        # 1) 显式 --interrupted-only 时，严格仅救真正断流且无缺工具的 tid_interrupted_11
        r_strict = run_runner(
            self.home, "--max-concurrency", "4", "tick",
            "--rescue-only", "--interrupted-only", "--hours", "24", "--max-resume-slots", "4",
            "--dry-run", "--json",
        )
        self.assertEqual(r_strict.returncode, 0, r_strict.stdout + r_strict.stderr)
        self.assertEqual([x["thread"] for x in json.loads(r_strict.stdout)["dispatched_resumes"]], [tid_interrupted_11[:12]])

        # 2) 默认模式：干净中断单 > 新鲜短单 > 严格 <15 轮已冷却缺工具单(1 次试救)；
        #    绝不碰 >=15 轮已闭合单(18/28)与 >=15 轮缺工具单(tid_missing_tool_over)！
        r = run_runner(
            self.home, "--max-concurrency", "4", "tick",
            "--rescue-only", "--hours", "24", "--max-resume-slots", "4",
            "--short-rescue-window-min", "25",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(
            [x["thread"] for x in data["dispatched_resumes"]],
            [tid_interrupted_11[:12], tid_closed_12_fresh[:12], tid_missing_tool[:12]],
        )
        self.assertEqual(data["resume_blocked_by_reason"].get("missing_tool_output"), 1)
        self._wait_workers_done(3, codex_home=self.home)

        # 3) 不传 --short-rescue-window-min（默认 24 小时）：40 分钟前的 tid_closed_12_old 必须被拾取，
        #    且已试救过 1 次的 tid_missing_tool 若仍未达标也绝不再重复试救！
        r_24h = run_runner(
            self.home, "--max-concurrency", "4", "tick",
            "--rescue-only", "--hours", "24", "--max-resume-slots", "4",
            "--dry-run", "--json",
        )
        self.assertEqual(r_24h.returncode, 0, r_24h.stdout + r_24h.stderr)
        self.assertEqual([x["thread"] for x in json.loads(r_24h.stdout)["dispatched_resumes"]], [tid_closed_12_old[:12]])

        caps = [json.loads(p.read_text(encoding="utf-8")) for p in self.capture_dir.glob("cap_*.json")]
        resume_caps = {c["args"][c["args"].index("resume") + 1]: c["args"][-1] for c in caps if "resume" in c["args"]}
        self.assertEqual(set(resume_caps.keys()), {tid_interrupted_11, tid_closed_12_fresh, tid_missing_tool})
        self.assertIn("连接中断", resume_caps[tid_interrupted_11])
        self.assertNotIn("连接中断", resume_caps[tid_closed_12_fresh])
        for rprompt in resume_caps.values():
            for forbidden in ("35 轮", "25 轮", "15 轮", "安全冗余", "凑轮"):
                self.assertNotIn(forbidden, rprompt)


    def test_validate_blocks_copyleft_license_and_ungitignored_dotenv(self) -> None:
        """派发预检必须拦截 GPL/AGPL/LGPL 开源许可项目与未进 .gitignore 的 .env 项目，放行干净 MIT 项目。"""
        gpl_proj = self.root / "proj_gpl"
        gpl_proj.mkdir(parents=True, exist_ok=True)
        (gpl_proj / "package.json").write_text('{"name": "demo", "license": "AGPL-3.0-only"}', encoding="utf-8")

        dotenv_proj = self.root / "proj_dotenv"
        dotenv_proj.mkdir(parents=True, exist_ok=True)
        (dotenv_proj / ".env").write_text("LOCAL_PORT=8080\n", encoding="utf-8")

        ok_proj = self.root / "proj_mit"
        ok_proj.mkdir(parents=True, exist_ok=True)
        (ok_proj / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        (ok_proj / ".env").write_text("LOCAL_PORT=8080\n", encoding="utf-8")
        (ok_proj / ".gitignore").write_text(".env\n", encoding="utf-8")

        manifest = self.root / "tasks_rules.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "ok-mit", "cwd": str(ok_proj), "prompt": "完善 MIT 项目边界校验并运行全量单元测试验收。"},
                        {"id": "bad-agpl", "cwd": str(gpl_proj), "prompt": "修复 AGPL 项目中的解析器边界异常并补充测试。"},
                        {"id": "bad-dotenv", "cwd": str(dotenv_proj), "prompt": "重构配置加载模块并验证全部回归测试通过。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = run_runner(self.home, "validate", "--tasks", str(manifest), "--json")
        self.assertEqual(res.returncode, 2)
        data = json.loads(res.stdout)
        self.assertEqual(data["valid_ids"], ["ok-mit"])
        codes = {iss["code"] for iss in data["issues"]}
        self.assertEqual(codes, {"cwd_copyleft_license_blocked", "cwd_dotenv_not_gitignored"})

    def test_multi_turn_progressive_session_reasoning_effort_and_round_cap(self) -> None:
        """验证单任务多回合递进（turns: [t1, t2, t3] + reasoning_effort）与达到 max_target_rounds 时优雅早停。"""
        tid_full = "bbbb1111-2222-4333-8444-555555555555"
        tid_cap = "cccc1111-2222-4333-8444-666666666666"
        py = self.root / "mock_codex_mt.py"
        code = (
            "import json, pathlib, sys, time\n"
            f"cap_dir = pathlib.Path({str(self.capture_dir)!r})\n"
            f"sdir = pathlib.Path({str(self.sessions)!r})\n"
            f"tid_full = {tid_full!r}\n"
            f"tid_cap = {tid_cap!r}\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    sys.exit(0)\n"
            "idx = len(list(cap_dir.glob('mt_*.json')))\n"
            "(cap_dir / f'mt_{idx}_{int(time.time()*1000)}.json').write_text(json.dumps({'args': args}, ensure_ascii=False), encoding='utf-8')\n"
            "prompt = args[-1]\n"
            "if 'resume' not in args:\n"
            "    tid = tid_cap if 'CAP_TASK' in prompt else tid_full\n"
            "    p = sdir / f'rollout-{tid}.jsonl'\n"
            "    rows = [\n"
            "        {'type': 'session_meta', 'payload': {'id': tid, 'cwd': str(pathlib.Path.cwd()), 'source': 'exec'}},\n"
            "        {'type': 'turn_context', 'payload': {'turn': 0}},\n"
            "        {'type': 'event_msg', 'payload': {'type': 'task_started'}},\n"
            "    ]\n"
            "    n_rounds = 18 if tid == tid_cap else 9\n"
            "    for i in range(n_rounds):\n"
            "        rows.append({'type': 'token_usage_record', 'payload': {'total_tokens': (i + 1) * 100}})\n"
            "        rows.append({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': f't1_{i}'}})\n"
            "        rows.append({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': f't1_{i}'}})\n"
            "    rows.append({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 't1 done'}})\n"
            "    rows.append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 't1 done'}})\n"
            "    p.write_text('\\n'.join(json.dumps(r) for r in rows) + '\\n', encoding='utf-8')\n"
            "    print(json.dumps({'type': 'thread.started', 'thread_id': tid}))\n"
            "else:\n"
            "    tid = args[args.index('resume') + 1]\n"
            "    p = sdir / f'rollout-{tid}.jsonl'\n"
            "    add_rounds = 20 if tid == tid_cap else 9\n"
            "    with p.open('a', encoding='utf-8') as fh:\n"
            "        fh.write(json.dumps({'type': 'turn_context', 'payload': {'turn': 1}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}}) + '\\n')\n"
            "        for i in range(add_rounds):\n"
            "            fh.write(json.dumps({'type': 'token_usage_record', 'payload': {'total_tokens': 9000 + i}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': f'tk_{idx}_{i}'}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': f'tk_{idx}_{i}'}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 'ok'}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'ok'}}) + '\\n')\n"
            "    print('resumed ok')\n"
            "sys.exit(0)\n"
        )
        py.write_text(code, encoding="utf-8")
        if os.name == "nt":
            mock_mt = self.root / "mock_codex_mt.cmd"
            mock_mt.write_text(f'@echo off\r\n"{sys.executable}" -B "{py}" %*\r\n', encoding="utf-8")
        else:
            mock_mt = self.root / "mock_codex_mt.sh"
            mock_mt.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{py}" "$@"\n', encoding="utf-8")
            mock_mt.chmod(0o755)

        manifest = self.root / "tasks_mt.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "mt-full-3",
                            "cwd": str(self.proj),
                            "reasoning_effort": "medium",
                            "turns": [
                                "FULL_TASK 第一回合定位解析器边界缺陷并只跑定向单测验证修复生效。",
                                "FULL_TASK 第二回合核查调用链异常分支并补充回归用例复跑定向测试。",
                                "FULL_TASK 第三回合执行轻量静态检查与 diff 核对确认零告警后收尾。",
                            ],
                        },
                        {
                            "id": "mt-cap-early",
                            "cwd": str(self.proj),
                            "reasoning_effort": "medium",
                            "turns": [
                                "CAP_TASK 第一回合定位复杂状态机边界问题并跑定向单测修复。",
                                "CAP_TASK 第二回合补齐关联并发路径回归测试并验证全绿。",
                                "CAP_TASK 第三回合应该因累计轮数已满 35 轮而被软上限优雅早停。",
                            ],
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        rv = run_runner(self.home, "validate", "--tasks", str(manifest), "--json")
        self.assertEqual(rv.returncode, 0, rv.stdout + rv.stderr)
        self.assertEqual(json.loads(rv.stdout)["valid_count"], 2)

        rt = run_runner(
            self.home, "--max-concurrency", "10", "tick",
            "--tasks", str(manifest), "--max-target-rounds", "35",
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_mt), "--json",
        )
        self.assertEqual(rt.returncode, 0, rt.stdout + rt.stderr)
        workers = self._wait_workers_done(2, timeout=20.0)
        by_id = {w["id"]: w for w in workers}
        self.assertEqual(by_id["mt-full-3"]["status"], "done")
        self.assertEqual(by_id["mt-full-3"]["completed_turns"], 3)
        self.assertEqual(by_id["mt-full-3"]["thread_id"], tid_full)

        # mt-cap-early ran Turn 1 (18 rounds) + Turn 2 (20 rounds = 38 >= 35), so Turn 3 stops gracefully as done!
        self.assertEqual(by_id["mt-cap-early"]["status"], "done")
        self.assertEqual(by_id["mt-cap-early"]["completed_turns"], 2)
        self.assertEqual(by_id["mt-cap-early"].get("early_stop_reason"), "target_rounds_reached")

        caps = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.capture_dir.glob("mt_*.json"))]
        # Total CLI calls: 3 for mt-full-3 + 2 for mt-cap-early = 5
        self.assertEqual(len(caps), 5)
        for c in caps:
            self.assertIn('model_reasoning_effort="medium"', c["args"])

    def test_multi_turn_enforces_min_two_user_turns_and_consistent_model_flag(self) -> None:
        """即使第一回合助手轮数已超 max_target_rounds，也必须至少完成 2 个用户回合后再优雅早停；且全程透传同一 -m 模型参数。"""
        self.assertEqual(runner.DEFAULT_MAX_TARGET_ROUNDS, 20)
        self.assertEqual(runner.DEFAULT_MIN_SESSION_TURNS, 2)
        tid_heavy = "dddd1111-2222-4333-8444-777777777777"
        py = self.root / "mock_codex_model.py"
        code = (
            "import json, pathlib, sys, time\n"
            f"cap_dir = pathlib.Path({str(self.capture_dir)!r})\n"
            f"sdir = pathlib.Path({str(self.sessions)!r})\n"
            f"tid = {tid_heavy!r}\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    sys.exit(0)\n"
            "idx = len(list(cap_dir.glob('m2_*.json')))\n"
            "(cap_dir / f'm2_{idx}_{int(time.time()*1000)}.json').write_text(json.dumps({'args': args}, ensure_ascii=False), encoding='utf-8')\n"
            "p = sdir / f'rollout-{tid}.jsonl'\n"
            "if 'resume' not in args:\n"
            "    rows = [\n"
            "        {'type': 'session_meta', 'payload': {'id': tid, 'cwd': str(pathlib.Path.cwd()), 'source': 'exec'}},\n"
            "        {'type': 'turn_context', 'payload': {'turn': 0}},\n"
            "        {'type': 'event_msg', 'payload': {'type': 'task_started'}},\n"
            "    ]\n"
            "    for i in range(30):\n"
            "        rows.append({'type': 'token_usage_record', 'payload': {'total_tokens': (i + 1) * 100}})\n"
            "        rows.append({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': f'h1_{i}'}})\n"
            "        rows.append({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': f'h1_{i}'}})\n"
            "    rows.append({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 't1 done'}})\n"
            "    rows.append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 't1 done'}})\n"
            "    p.write_text('\\n'.join(json.dumps(r) for r in rows) + '\\n', encoding='utf-8')\n"
            "    print(json.dumps({'type': 'thread.started', 'thread_id': tid}))\n"
            "else:\n"
            "    with p.open('a', encoding='utf-8') as fh:\n"
            "        fh.write(json.dumps({'type': 'turn_context', 'payload': {'turn': 1}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}}) + '\\n')\n"
            "        for i in range(5):\n"
            "            fh.write(json.dumps({'type': 'token_usage_record', 'payload': {'total_tokens': 5000 + i}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': f'h2_{i}'}}) + '\\n')\n"
            "            fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': f'h2_{i}'}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 't2 done'}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 't2 done'}}) + '\\n')\n"
            "    print('resumed ok')\n"
            "sys.exit(0)\n"
        )
        py.write_text(code, encoding="utf-8")
        if os.name == "nt":
            mock_bin = self.root / "mock_codex_model.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" -B "{py}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = self.root / "mock_codex_model.sh"
            mock_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{py}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        manifest = self.root / "tasks_model_min2.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "mt-min2-ultra",
                            "cwd": str(self.proj),
                            "model": "gpt-6.3-astra",
                            "reasoning_effort": "ultra",
                            "turns": [
                                "只读排查目标模块边界问题并确认现有定向单测基线，暂不改源码。",
                                "实施最小源码修复并跑定向单测验证核心问题已解决。",
                                "补充边界回归测试并修通全部新增用例。",
                                "执行轻量静态检查与 diff 核对完成验收收尾。",
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        rt = run_runner(
            self.home, "--max-concurrency", "10", "tick",
            "--tasks", str(manifest), "--max-target-rounds", "28",
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_bin), "--json",
        )
        self.assertEqual(rt.returncode, 0, rt.stdout + rt.stderr)
        workers = self._wait_workers_done(1, timeout=20.0)
        w = workers[0]
        self.assertEqual(w["status"], "done")
        # Turn 1 hit 30 >= 28, but min_session_turns=2 forces Turn 2 to run; Turn 3 then stops gracefully!
        self.assertEqual(w["completed_turns"], 2)
        self.assertEqual(w.get("early_stop_reason"), "target_rounds_reached")
        self.assertEqual(w.get("last_assistant_rounds"), 35)
        self.assertEqual(w.get("model"), "gpt-6.3-astra")
        caps = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.capture_dir.glob("m2_*.json"))]
        self.assertEqual(len(caps), 2)
        for c in caps:
            self.assertIn("-m", c["args"])
            self.assertEqual(c["args"][c["args"].index("-m") + 1], "gpt-6.3-astra")
            self.assertIn('model_reasoning_effort="ultra"', c["args"])

    def test_zero_progress_exit0_short_reply_breaks_watch_loop_and_enforces_cooldown(self) -> None:
        """实测回归（防 Muse 60 秒空转死循环把用户轮数刷到 6 轮）：
        1) 正常收尾短会话(4 轮 NEED_RESUME)回补后若模型 exit=0 只回纯文字(0 工具调用、轮数仍=4)，
           必须第 1 次立刻熔断拉入 UNRECOVERABLE(retry_cap)，下一次 tick/watch 绝不再重派；
        2) 中途断流会话(6 轮 INTERRUPTED)回补后若仅微增 1 轮仍未达标，下一次 tick 必须命中 resume_cooldown(180s) 不得每分钟狂刷，
           且累计回补到上限后自动熔断。
        """
        tid_short_stubborn = "ffff0001-0000-4000-8000-888888888888"
        tid_intr_creep = "ffff0002-0000-4000-8000-888888888888"

        # 构造 4 轮正常收尾短会话
        rows_short = [
            {"type": "session_meta", "payload": {"id": tid_short_stubborn, "cwd": str(self.proj), "source": "exec"}},
            {"type": "turn_context", "payload": {"turn": 0}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
        ]
        for i in range(4):
            rows_short.append({"type": "token_usage_record", "payload": {"total_tokens": (i + 1) * 100}})
            rows_short.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"s_{i}"}})
            rows_short.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"s_{i}"}})
        rows_short.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "all done"}})
        rows_short.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "all done"}})
        write_jsonl(self.sessions / f"rollout-{tid_short_stubborn}.jsonl", rows_short, age_sec=120)

        # 构造 6 轮断流中断会话
        write_jsonl(self.sessions / f"rollout-{tid_intr_creep}.jsonl", make_interrupted_session(tid_intr_creep, str(self.proj), 6), age_sec=120)

        # Mock codex：
        # - 对 tid_short_stubborn：exit=0 但仅写一条纯文字回复（不调工具 -> 有效工具轮仍为 4，用户轮变 2）
        # - 对 tid_intr_creep：exit=0 且仅增 1 轮工具调用（6 -> 7，仍未满 15，但未闭合/未达标）
        py = self.root / "mock_codex_short_reply.py"
        py.write_text(
            "import json, pathlib, sys\n"
            f"sdir = pathlib.Path({str(self.sessions)!r})\n"
            f"t_short = {tid_short_stubborn!r}\n"
            f"t_intr = {tid_intr_creep!r}\n"
            "args = sys.argv[1:]\n"
            "tid = args[args.index('resume') + 1]\n"
            "p = sdir / f'rollout-{tid}.jsonl'\n"
            "with p.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'type': 'turn_context', 'payload': {'turn': 9}}) + '\\n')\n"
            "    fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}}) + '\\n')\n"
            "    fh.write(json.dumps({'type': 'token_usage_record', 'payload': {'total_tokens': 5000}}) + '\\n')\n"
            "    if tid == t_intr:\n"
            "        fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': 'creep_1'}}) + '\\n')\n"
            "        fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': 'creep_1'}}) + '\\n')\n"
            "    fh.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 'nothing left'}}) + '\\n')\n"
            "    fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'nothing left'}}) + '\\n')\n"
            "print('short reply ok')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_bin = self.root / "mock_codex_short_reply.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" -B "{py}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = self.root / "mock_codex_short_reply.sh"
            mock_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{py}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        # Tick 1：派发两条回补（tid_intr_creep 与 tid_short_stubborn）
        r1 = run_runner(
            self.home, "--max-concurrency", "4", "tick",
            "--rescue-only", "--hours", "24", "--max-resume-slots", "4",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_bin), "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual(len(json.loads(r1.stdout)["dispatched_resumes"]), 2)
        workers = self._wait_workers_done(2, timeout=20.0)
        by_tid = {w["thread_id"]: w for w in workers}
        # tid_short_stubborn 零进展 exit=0 -> 立刻 exit=3 (unrecoverable/retry_cap)
        self.assertEqual(by_tid[tid_short_stubborn]["exit_code"], 3)
        self.assertEqual(by_tid[tid_short_stubborn]["error_kind"], "unrecoverable")
        self.assertIn(tid_short_stubborn, guard.load_unrecoverable(str(self.home)))
        # tid_intr_creep 虽有微增(+1轮)，但写下了 last_attempt_at，立即进入 180s 冷却退避
        self.assertEqual(by_tid[tid_intr_creep]["exit_code"], 2)

        # Tick 2（模拟 60 秒后下一次 watch 巡检）：两条均不得被重复派发！
        r2 = run_runner(
            self.home, "--max-concurrency", "4", "tick",
            "--rescue-only", "--hours", "24", "--max-resume-slots", "4",
            "--dry-run", "--json",
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["dispatched_resumes"], [])

    def test_muse_field_bugs_status_active_fallback_breaker_nonzero_task_grounded_resume_and_finish_grace(self) -> None:
        """覆盖 Muse 线上复盘全部 4 类新坑：
        1) status 不传密钥/账号时自动回退到当前 active_account（绝不再误读基础空账号导致 paused 口径相反）；
        2) breaker 恢复后落盘 recommended_max_concurrency 绝不写 0；
        3) 刚结束(<60s)短会话受 finish_grace 保护，并在 status/tick 的 blocked_by_reason 里明确公示原因；
        4) 回补已过宽限期的短会话时自动从 --tasks 清单注入原任务具体内容（驱动模型真干活涨轮数）。
        """
        self._write_clean_relay_config("TEST_MUSE_KEY")
        env_a = {"TEST_MUSE_KEY": "muse_acct_primary_val"}
        env_b = {"TEST_MUSE_KEY": "muse_acct_second_val"}
        self.assertEqual(run_runner(self.home, "accounts", "--bind-primary", "--json", extra_env=env_a).returncode, 0)
        r_sw = run_runner(self.home, "switch-account", "--label", "acc2", "--json", extra_env=env_b)
        self.assertEqual(r_sw.returncode, 0, r_sw.stdout + r_sw.stderr)
        iso_b = pathlib.Path(json.loads(r_sw.stdout)["account"]["effective_home"])

        # 暂停 acc2 并触发一次 record_success 验证磁盘 breaker 不写 0
        self.assertEqual(run_runner(self.home, "pause", "--reason", "muse_hold", "--json", extra_env=env_b).returncode, 0)
        guard.record_success(str(iso_b), 2)
        raw_brk = json.loads(guard.breaker_path(str(iso_b)).read_text(encoding="utf-8"))
        self.assertEqual(raw_brk["recommended_max_concurrency"], 2)

        # 不传 env_b、不传 --account 调 status -> 必须自动落到当前活跃账号 acc2 且 paused=True！
        r_st_noenv = run_runner(self.home, "--max-concurrency", "2", "status", "--json")
        self.assertEqual(r_st_noenv.returncode, 0, r_st_noenv.stdout + r_st_noenv.stderr)
        dst = json.loads(r_st_noenv.stdout)
        self.assertEqual(dst["account"]["label"], "acc2")
        self.assertEqual(dst["account"]["reason"], "active_account_fallback_no_key_in_env")
        self.assertTrue(dst["paused"])
        self.assertEqual(dst["effective_max_concurrency"], 2)

        # 构造两个短会话：一个刚结束 15 秒（应被 finish_grace 拦截），一个已结束 180 秒（应带原任务内容回补）
        proj_grace = self.root / "proj_grace"
        proj_ready = self.root / "proj_ready"
        proj_grace.mkdir(parents=True, exist_ok=True)
        proj_ready.mkdir(parents=True, exist_ok=True)
        t_grace = "aaaa9901-0000-4000-8000-999999999999"
        t_ready = "aaaa9902-0000-4000-8000-999999999999"

        def make_short_closed(tid: str, cwd: pathlib.Path, rounds: int) -> list[dict]:
            rows = [
                {"type": "session_meta", "payload": {"id": tid, "cwd": str(cwd), "source": "exec"}},
                {"type": "turn_context", "payload": {"turn": 0}},
                {"type": "event_msg", "payload": {"type": "task_started"}},
            ]
            for i in range(rounds):
                rows.append({"type": "token_usage_record", "payload": {"total_tokens": (i + 1) * 100}})
                rows.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"m_{i}"}})
                rows.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"m_{i}"}})
            rows.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "done"}})
            rows.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}})
            return rows

        b_sessions = iso_b / "sessions"
        b_sessions.mkdir(parents=True, exist_ok=True)
        write_jsonl(b_sessions / f"rollout-{t_grace}.jsonl", make_short_closed(t_grace, proj_grace, 8), age_sec=15)
        write_jsonl(b_sessions / f"rollout-{t_ready}.jsonl", make_short_closed(t_ready, proj_ready, 10), age_sec=180)

        manifest = self.root / "tasks_muse.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "t-grace", "cwd": str(proj_grace), "prompt": "修补路由缓存过期清理并发边界并补充回归测试。"},
                        {"id": "t-ready", "cwd": str(proj_ready), "prompt": "修复流式分块解码器在畸形长度头下的越界异常并补充边界单测。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # status 必须明示候选=2、可派=1、blocked_by_reason={"finish_grace": 1}
        r_st2 = run_runner(self.home, "--max-concurrency", "2", "status", "--tasks", str(manifest), "--json")
        self.assertEqual(r_st2.returncode, 0, r_st2.stdout + r_st2.stderr)
        rov = json.loads(r_st2.stdout)["resume_overview"]
        self.assertEqual(rov["candidates_total"], 2)
        self.assertEqual(rov["eligible_now"], 1)
        self.assertEqual(rov["blocked_by_reason"].get("finish_grace"), 1)

        # tick --rescue-only 必须跳过刚结束的 t_grace，只派 t_ready，且回补提示词内直接携带原任务关键词！
        mock_ok = self._create_mock_codex("ok")
        r_tk = run_runner(
            self.home, "--max-concurrency", "2", "tick",
            "--rescue-only", "--tasks", str(manifest), "--hours", "24",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
            extra_env=env_b,
        )
        self.assertEqual(r_tk.returncode, 0, r_tk.stdout + r_tk.stderr)
        dtk = json.loads(r_tk.stdout)
        self.assertEqual([x["thread"] for x in dtk["dispatched_resumes"]], [t_ready[:12]])
        self.assertEqual(dtk["dispatched_resumes"][0]["prompt_source"], "task_grounded_short_followup")
        self.assertEqual(dtk["resume_blocked_by_reason"].get("finish_grace"), 1)
        self._wait_workers_done(1, codex_home=iso_b)

        caps = [json.loads(p.read_text(encoding="utf-8")) for p in self.capture_dir.glob("cap_*.json")]
        resume_caps = [c for c in caps if "resume" in c["args"]]
        self.assertEqual(len(resume_caps), 1)
        sent_prompt = resume_caps[0]["args"][-1]
        self.assertIn("流式分块解码器", sent_prompt)
        self.assertIn("git diff", sent_prompt)

    def test_under_floor_429_backfill_prioritized_over_new_tasks(self) -> None:
        """24h 内因 429 断流且严格 <15 轮、无缺工具的旧会话，在额度/限流恢复后应优先于新任务回补；
        同时 >=15 轮 429 会话和缺工具会话必须继续被安全挡住。"""
        proj_429 = self.root / "proj_429_rescue"
        proj_new = self.root / "proj_new_task"
        proj_429.mkdir(parents=True, exist_ok=True)
        proj_new.mkdir(parents=True, exist_ok=True)

        t_429_short = "bbbb4291-0000-4000-8000-111111111111"
        t_429_over = "bbbb4292-0000-4000-8000-222222222222"
        t_missing = "bbbb4293-0000-4000-8000-333333333333"

        def make_429_session(tid: str, cwd: pathlib.Path, rounds: int, *, unclosed: bool = False, missing_tool: bool = False) -> list[dict]:
            rows = [
                {"type": "session_meta", "payload": {"id": tid, "cwd": str(cwd), "source": "exec"}},
                {"type": "turn_context", "payload": {"turn": 0}},
                {"type": "event_msg", "payload": {"type": "task_started"}},
            ]
            for i in range(rounds):
                rows.append({"type": "token_usage_record", "payload": {"total_tokens": (i + 1) * 100}})
                rows.append({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"c_{i}"}})
                if not (missing_tool and i == rounds - 1):
                    rows.append({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"c_{i}"}})
            if not unclosed:
                rows.append({"type": "event_msg", "payload": {"type": "task_complete", "error": "HTTP 429 Too Many Requests"}})
            else:
                rows.append({"type": "event_msg", "payload": {"type": "error", "message": "HTTP 429 Too Many Requests"}})
            return rows

        sessions = self.home / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        # 6 hours ago (well within 24h and past 180s cooldown)
        write_jsonl(sessions / f"rollout-{t_429_short}.jsonl", make_429_session(t_429_short, proj_429, 9), age_sec=21600)
        write_jsonl(sessions / f"rollout-{t_429_over}.jsonl", make_429_session(t_429_over, proj_429, 16, unclosed=True), age_sec=21600)
        write_jsonl(sessions / f"rollout-{t_missing}.jsonl", make_429_session(t_missing, proj_429, 16, unclosed=True, missing_tool=True), age_sec=21600)

        manifest = self.root / "tasks_429_prio.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "new-1", "cwd": str(proj_new), "prompt": "检查并修复配置合并器的空字段边界问题并补单测。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # status shows 1 eligible (<15 429), 1 check_rate_limit (>=15), 1 missing_tool_output
        r_st = run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json")
        self.assertEqual(r_st.returncode, 0, r_st.stdout + r_st.stderr)
        rov = json.loads(r_st.stdout)["resume_overview"]
        self.assertTrue(rov["under_floor_429_rescue_enabled"])
        self.assertEqual(rov["eligible_now"], 1)
        self.assertEqual(rov["blocked_by_reason"].get("check_rate_limit"), 1)
        self.assertEqual(rov["blocked_by_reason"].get("missing_tool_output"), 1)

        # tick with concurrency=1 MUST allocate the sole slot to the <15 429 backfill instead of new-1!
        mock_ok = self._create_mock_codex("ok")
        r_tk = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--hours", "24",
            "--stagger-sec", "0", "--jitter", "0", "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r_tk.returncode, 0, r_tk.stdout + r_tk.stderr)
        dtk = json.loads(r_tk.stdout)
        self.assertEqual([x["thread"] for x in dtk["dispatched_resumes"]], [t_429_short[:12]])
        self.assertEqual(dtk["dispatched_new_tasks"], [])
        self._wait_workers_done(1, codex_home=self.home)

        caps = [json.loads(p.read_text(encoding="utf-8")) for p in self.capture_dir.glob("cap_*.json")]
        self.assertTrue(any("resume" in c["args"] and t_429_short in c["args"] for c in caps))

    def test_403_session_policy_blocked_in_new_worker_does_not_halt_other_tasks(self) -> None:
        """单会话触发 403 安全策略屏蔽（不影响其他会话）时：严禁触发全局 HALT_403，
        仅将该任务封顶标记 session_policy_blocked，下一轮 tick 照常派发其他任务。"""
        proj1 = self.root / "proj_policy_1"
        proj2 = self.root / "proj_policy_2"
        proj1.mkdir(parents=True, exist_ok=True)
        proj2.mkdir(parents=True, exist_ok=True)
        manifest = self.root / "tasks_policy_403.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "p-blocked", "cwd": str(proj1), "prompt": "核查配置加载边界并补单测。"},
                        {"id": "p-healthy", "cwd": str(proj2), "prompt": "修复路由缓存失效问题并补回归测试。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # Custom mock codex returning single-session 403 policy block
        py_blk = self.root / "mock_codex_policy_403.py"
        py_blk.write_text(
            "import sys\n"
            "sys.stderr.write('unexpected status 403 Forbidden: 该会话已被安全策略屏蔽，请新开会话继续（不影响你的其他会话）\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_blk = self.root / "mock_codex_policy_403.cmd"
            mock_blk.write_text(f'@echo off\r\n"{sys.executable}" "{py_blk}" %*\r\n', encoding="utf-8")
        else:
            mock_blk = self.root / "mock_codex_policy_403.sh"
            mock_blk.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_blk}" "$@"\n', encoding="utf-8")
            mock_blk.chmod(0o755)

        r1 = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_blk), "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual([x["id"] for x in json.loads(r1.stdout)["dispatched_new_tasks"]], ["p-blocked"])
        self._wait_workers_done(1, codex_home=self.home)

        # Breaker MUST stay OPEN; p-blocked MUST be attempts=999 & error_kind=session_policy_blocked
        st = json.loads(run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json").stdout)
        self.assertEqual(st["breaker"]["state"], "OPEN")
        w_blk = [w for w in st["recent_new_workers"] if w.get("id") == "p-blocked"][0]
        self.assertEqual((w_blk["status"], w_blk["error_kind"], w_blk["attempts"]), ("failed", "session_policy_blocked", 999))

        # Next tick MUST skip p-blocked and dispatch p-healthy cleanly!
        mock_ok = self._create_mock_codex("ok")
        r2 = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual([x["id"] for x in json.loads(r2.stdout)["dispatched_new_tasks"]], ["p-healthy"])
        self._wait_workers_done(2, codex_home=self.home)

    def test_relay_secret_intercept_with_repo_invalid_api_key_noise_does_not_halt_403_or_retry(self) -> None:
        """实测回归（p020b crewAI 误触发 HALT_403 根因）：
        当仓库单测 stdout/stderr 中出现 'Invalid API key' 等文本且随后触发站方“请求已拦截，未转发”凭据拦截时，
        绝不可误触全局 HALT_403 熔断，也不得退回 attempts 原地二次重试；下一轮 tick 照常派发后续健康任务。
        """
        proj1 = self.root / "proj_sec_noise_1"
        proj2 = self.root / "proj_sec_noise_2"
        proj1.mkdir(parents=True, exist_ok=True)
        proj2.mkdir(parents=True, exist_ok=True)
        manifest = self.root / "tasks_sec_noise.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "p-sec-noise", "cwd": str(proj1), "prompt": "核查客户端工厂清理逻辑并补回归测试。"},
                        {"id": "p-next-ok", "cwd": str(proj2), "prompt": "修复路由前缀匹配边界问题并补单测。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        py_mock = self.root / "mock_codex_sec_noise.py"
        py_mock.write_text(
            "import sys\n"
            "sys.stderr.write('repo test fixture: Invalid API key\\n' + ('a' * 5000) + '\\n')\n"
            "sys.stderr.write('ERROR: {\"error\":{\"code\":\"invalid_request_error\",\"message\":\"请求已拦截，未转发。请检查对话和工具输出中疑似Authorization 认证头或凭据字段的内容，移除或脱敏后重试，或新开会话。\",\"type\":\"invalid_request_error\"}}\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_bin = self.root / "mock_codex_sec_noise.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" "{py_mock}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = self.root / "mock_codex_sec_noise.sh"
            mock_bin.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_mock}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        r1 = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_bin), "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self._wait_workers_done(1, codex_home=self.home)

        st = json.loads(run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json").stdout)
        self.assertEqual(st["breaker"]["state"], "OPEN")
        w_sec = [w for w in st["recent_new_workers"] if w.get("id") == "p-sec-noise"][0]
        self.assertEqual((w_sec["status"], w_sec["error_kind"], w_sec["attempts"]), ("failed", "relay_secret", 999))

        mock_ok = self._create_mock_codex("ok")
        r2 = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_ok), "--json",
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual([x["id"] for x in json.loads(r2.stdout)["dispatched_new_tasks"]], ["p-next-ok"])
        self._wait_workers_done(2, codex_home=self.home)

    def test_internal_project_and_assistant_turns_limit_in_new_worker(self) -> None:
        """新规回归：
        1) 新任务命中「检测到企业内部项目」(即使带 403) -> attempts=999、breaker 保持 OPEN、不重试；
        2) 新任务已跑满 15+ 轮后命中 assistant_turns_limit(即使带 429) -> 优雅标为 done(session_cap_80_95)、breaker 保持 OPEN。
        """
        proj1 = self.root / "proj_corp_blk"
        proj2 = self.root / "proj_cap80"
        proj1.mkdir(parents=True, exist_ok=True)
        proj2.mkdir(parents=True, exist_ok=True)
        manifest = self.root / "tasks_new_rules.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "p-corp", "cwd": str(proj1), "prompt": "核查配置解析边界并补单测。"},
                        {"id": "p-cap80", "cwd": str(proj2), "prompt": "核查路由表边界并补回归测试。"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        py_corp = self.root / "mock_corp.py"
        py_corp.write_text(
            "import sys\n"
            "if '--help' in sys.argv: sys.exit(0)\n"
            "sys.stderr.write('HTTP 403 Forbidden: 检测到企业内部项目 — 会话中检测到企业内网系统、内部仓库或其他明确的工作项目特征。\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        mock_corp = self.root / ("mock_corp.cmd" if os.name == "nt" else "mock_corp.sh")
        if os.name == "nt":
            mock_corp.write_text(f'@echo off\r\n"{sys.executable}" "{py_corp}" %*\r\n', encoding="utf-8")
        else:
            mock_corp.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_corp}" "$@"\n', encoding="utf-8")
            mock_corp.chmod(0o755)

        r1 = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_corp), "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self._wait_workers_done(1, codex_home=self.home)
        st1 = json.loads(run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json").stdout)
        self.assertEqual(st1["breaker"]["state"], "OPEN")
        w1 = [w for w in st1["recent_new_workers"] if w.get("id") == "p-corp"][0]
        self.assertEqual((w1["status"], w1["error_kind"], w1["attempts"]), ("failed", "internal_project_blocked", 999))

        # Next task hits assistant_turns_limit (with HTTP 429) after writing 20 rounds to rollout -> sealed done!
        tid_cap = "89898989-1111-4111-8111-000000000001"
        py_cap = self.root / "mock_cap80.py"
        py_cap.write_text(
            "import json, pathlib, sys\n"
            "if '--help' in sys.argv: sys.exit(0)\n"
            f"sdir = pathlib.Path({str(self.sessions)!r})\n"
            f"tid = {tid_cap!r}\n"
            f"cwd = {str(proj2)!r}\n"
            "rows = [\n"
            "    {'type': 'session_meta', 'payload': {'id': tid, 'cwd': cwd, 'source': 'exec'}},\n"
            "    {'type': 'turn_context', 'payload': {'turn': 0}},\n"
            "    {'type': 'event_msg', 'payload': {'type': 'task_started'}},\n"
            "]\n"
            "for i in range(20):\n"
            "    rows.append({'type': 'token_usage_record', 'payload': {'total_tokens': (i + 1) * 100}})\n"
            "    rows.append({'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'call_id': f'c_{i}'}})\n"
            "    rows.append({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'call_id': f'c_{i}'}})\n"
            "rows.append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'error': {'message': 'HTTP 429 assistant_turns_limit'}}})\n"
            "(sdir / f'rollout-{tid}.jsonl').write_text('\\n'.join(json.dumps(r) for r in rows) + '\\n', encoding='utf-8')\n"
            "print(f'session id: {tid}')\n"
            "sys.stderr.write('HTTP 429 Too Many Requests: assistant_turns_limit\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        mock_cap = self.root / ("mock_cap80.cmd" if os.name == "nt" else "mock_cap80.sh")
        if os.name == "nt":
            mock_cap.write_text(f'@echo off\r\n"{sys.executable}" "{py_cap}" %*\r\n', encoding="utf-8")
        else:
            mock_cap.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_cap}" "$@"\n', encoding="utf-8")
            mock_cap.chmod(0o755)

        r2 = run_runner(
            self.home, "--max-concurrency", "1", "tick",
            "--tasks", str(manifest), "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_cap), "--json",
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        workers2 = self._wait_workers_done(2, codex_home=self.home)
        st2 = json.loads(run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json").stdout)
        self.assertEqual(st2["breaker"]["state"], "OPEN")
        w2 = [w for w in workers2 if w.get("id") == "p-cap80"][0]
        self.assertEqual((w2["status"], w2.get("early_stop_reason"), w2.get("last_assistant_rounds")), ("done", "session_cap_80_95", 20))

    def test_watch_bounded_human_in_loop_max_new_tasks_and_stop_when_idle(self) -> None:
        """有界后台人工验收模式：watch --max-new-tasks 1 --stop-when-idle 仅跑 1 条任务后自动退出，绝不继续无人值守刷后续清单。"""
        projs = [self.root / f"proj_bound_{i}" for i in range(3)]
        for p in projs:
            p.mkdir(parents=True, exist_ok=True)
        manifest = self.root / "tasks_bounded.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": f"b-task-{i}", "cwd": str(projs[i]), "prompt": f"修复模块 {i} 的输入边界校验并补充单测。"}
                        for i in range(3)
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mock_ok = self._create_mock_codex("ok")
        rw = run_runner(
            self.home, "--max-concurrency", "1",
            "watch", "--tasks", str(manifest), "--interval", "1",
            "--max-new-tasks", "1", "--stop-when-idle",
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_ok),
        )
        self.assertEqual(rw.returncode, 0, rw.stdout + rw.stderr)
        self.assertIn("共新派 1 条", rw.stdout)
        st = json.loads(run_runner(self.home, "--max-concurrency", "1", "status", "--tasks", str(manifest), "--json").stdout)
        done_ids = [w["id"] for w in st["recent_new_workers"] if w.get("status") == "done"]
        self.assertEqual(done_ids, ["b-task-0"])
        self.assertEqual(st["manifest"]["pending_count"], 2)

    def test_turn1_over_30_rounds_stops_without_dispatching_turn2(self) -> None:
        """第 1 个用户回合完成后助手轮数 >30（如 31 轮）时，直接优雅收尾，绝不再派发第 2 轮以防超出 80 轮上限。"""
        self.assertEqual(runner.DEFAULT_TURN1_STOP_ROUNDS, 30)
        proj = self.root / "proj_turn1_stop"
        proj.mkdir(parents=True, exist_ok=True)
        tid_t1 = "cccccccc-dddd-4eee-8fff-111111111111"
        py_impl = self.root / "mock_codex_turn1_31.py"
        py_impl.write_text(
            f"""import json, os, pathlib, sys
args = sys.argv[1:]
if "--help" in args or "-h" in args:
    print("usage: codex exec --no-subagents")
    sys.exit(0)
cap = pathlib.Path({str(self.capture_dir)!r})
cap.mkdir(parents=True, exist_ok=True)
(cap / f"t1_{{len(list(cap.glob('t1_*.json')))}}.json").write_text(json.dumps(args, ensure_ascii=False), encoding="utf-8")
home = pathlib.Path(os.environ["CODEX_HOME"])
sdir = home / "sessions" / "2027" / "01" / "01"
sdir.mkdir(parents=True, exist_ok=True)
tid = {tid_t1!r}
rollout = sdir / f"rollout-2027-01-01T19-45-00-{{tid}}.jsonl"
recs = [
    {{"type": "session_meta", "payload": {{"id": tid, "cwd": {str(proj)!r}}}}},
    {{"type": "turn_context", "payload": {{"cwd": {str(proj)!r}, "model": "gpt-6.3-astra"}}}},
    {{"type": "event_msg", "payload": {{"type": "task_started"}}}},
]
for i in range(31):
    recs.extend([
        {{"type": "token_usage_record", "payload": {{"total_tokens": 10000 + i}}}},
        {{"type": "response_item", "payload": {{"type": "custom_tool_call", "call_id": f"c1_{{i}}"}}}},
        {{"type": "response_item", "payload": {{"type": "custom_tool_call_output", "call_id": f"c1_{{i}}"}}}},
    ])
recs.extend([
    {{"type": "response_item", "payload": {{"type": "message", "role": "assistant", "content": "turn 1 done with 31 rounds"}}}},
    {{"type": "event_msg", "payload": {{"type": "task_complete"}}}},
])
with rollout.open("a", encoding="utf-8") as f:
    for r in recs:
        f.write(json.dumps(r) + "\\n")
print(json.dumps({{"type": "thread.started", "thread_id": tid}}))
sys.exit(0)
""",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_bin = self.root / "mock_codex_turn1_31.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" "{py_impl}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = self.root / "mock_codex_turn1_31.sh"
            mock_bin.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_impl}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        manifest = self.root / "tasks_turn1_31.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "t1-stop-31",
                            "cwd": str(proj),
                            "model": "gpt-6.3-astra",
                            "reasoning_effort": "ultra",
                            "turns": [
                                "排查目标模块边界问题并实施最小修复与核心单测验证。",
                                "第二回合不应被派发：若第一回合已超过 30 轮则应直接收尾。",
                                "第三回合同样不应被派发。",
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        rt = run_runner(
            self.home, "--max-concurrency", "10", "tick",
            "--tasks", str(manifest),
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_bin), "--json",
        )
        self.assertEqual(rt.returncode, 0, rt.stdout + rt.stderr)
        workers = self._wait_workers_done(1, timeout=20.0)
        w = workers[0]
        self.assertEqual(w["status"], "done")
        self.assertEqual(w["completed_turns"], 1)
        self.assertEqual(w.get("early_stop_reason"), "turn1_rounds_cap_reached")
        self.assertEqual(w.get("last_assistant_rounds"), 31)
        caps = sorted(self.capture_dir.glob("t1_*.json"))
        self.assertEqual(len(caps), 1)

    def test_stream_stall_idle_timeout_and_no_false_403_on_agents_text(self) -> None:
        """实测回归：
        1) JSONL 普通输出里提及 codex-auto-review（如 AGENTS.md 守则）绝不误判为 auth_403_401；
        2) 流式卡死超过 --idle-timeout 后自动安全断开、标记 stream_stall_timeout 并绑定 thread_id，绝不触发 HALT_403。
        """
        benign_stdout = json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "text": "关闭 Codex 自动审批（codex-auto-review，避免触发 403）"},
        })
        err_txt = runner.guard.extract_cli_error_text(benign_stdout, "")
        self.assertNotEqual(runner.guard._classify_cli_failure(err_txt), "auth_403_401")
        self.assertNotEqual(runner.guard._classify_cli_failure(err_txt), "auth_403_auto_review")
        # Genuine 403 auto-review error still classifies properly
        real_403 = "ERROR: unexpected status 403 Forbidden: codex-auto-review is not supported"
        self.assertEqual(runner.guard._classify_cli_failure(real_403), "auth_403_auto_review")

        proj = self.root / "proj_stall"
        proj.mkdir(parents=True, exist_ok=True)
        tid_stall = "dddddddd-eeee-4fff-8111-222222222222"
        py_impl = self.root / "mock_codex_stall.py"
        py_impl.write_text(
            f"""import json, os, pathlib, sys, time
args = sys.argv[1:]
if "--help" in args or "-h" in args:
    print("usage: codex exec --no-subagents")
    sys.exit(0)
home = pathlib.Path(os.environ["CODEX_HOME"])
sdir = home / "sessions" / "2027" / "01" / "01"
sdir.mkdir(parents=True, exist_ok=True)
tid = {tid_stall!r}
rollout = sdir / f"rollout-2027-01-01T20-10-00-{{tid}}.jsonl"
rollout.write_text(json.dumps({{"type": "session_meta", "payload": {{"id": tid, "cwd": {str(proj)!r}}}}}) + "\\n", encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": tid}}), flush=True)
time.sleep(60)
""",
            encoding="utf-8",
        )
        if os.name == "nt":
            mock_bin = self.root / "mock_codex_stall.cmd"
            mock_bin.write_text(f'@echo off\r\n"{sys.executable}" "{py_impl}" %*\r\n', encoding="utf-8")
        else:
            mock_bin = self.root / "mock_codex_stall.sh"
            mock_bin.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_impl}" "$@"\n', encoding="utf-8")
            mock_bin.chmod(0o755)

        manifest = self.root / "tasks_stall.json"
        manifest.write_text(
            json.dumps({"tasks": [{"id": "stall-task", "cwd": str(proj), "turns": ["模拟长时间无响应流式假死任务，测试自动断开与绑定线程。"]}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        rt = run_runner(
            self.home, "--max-concurrency", "10", "tick",
            "--tasks", str(manifest), "--timeout", "120", "--idle-timeout", "1.5",
            "--stagger-sec", "0", "--jitter", "0",
            "--codex-bin", str(mock_bin), "--json",
        )
        self.assertEqual(rt.returncode, 0, rt.stdout + rt.stderr)
        workers = self._wait_workers_done(1, timeout=15.0)
        w = workers[0]
        self.assertEqual(w["status"], "failed")
        self.assertEqual(w["error_kind"], "stream_stall_timeout")
        self.assertEqual(w["thread_id"], tid_stall)
        st = json.loads(run_runner(self.home, "--max-concurrency", "10", "status", "--tasks", str(manifest), "--json").stdout)
        self.assertEqual(st["breaker"]["state"], "OPEN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
