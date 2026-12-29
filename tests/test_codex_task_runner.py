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
            "import json, pathlib, sys, time\n"
            f"cap_dir = pathlib.Path({str(self.capture_dir)!r})\n"
            f"mode = {mode!r}\n"
            f"sleep_sec = {sleep_sec!r}\n"
            "args = sys.argv[1:]\n"
            "if sleep_sec > 0:\n"
            "    time.sleep(sleep_sec)\n"
            "rec = {'args': args, 'time': time.time()}\n"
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
            "            for i in range(6):\n"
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

    def _wait_workers_done(self, expected_count: int, timeout: float = 15.0) -> list[dict]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            workers = runner.reconcile_workers(str(self.home))
            finished = [w for w in workers if w.get("status") in ("done", "failed")]
            if len(finished) >= expected_count:
                return workers
            time.sleep(0.15)
        return runner.reconcile_workers(str(self.home))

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

        # Verify new tasks received 25-35 soft-closing contract
        caps = [json.loads(p.read_text(encoding="utf-8")) for p in self.capture_dir.glob("cap_*.json")]
        new_caps = [c for c in caps if "resume" not in c["args"]]
        self.assertEqual(len(new_caps), 2)
        self.assertIn("25-35", new_caps[0]["args"][-1])
        self.assertIn("HANDOFF.md", new_caps[0]["args"][-1])
        self.assertIn("spawn_agent", new_caps[0]["args"][-1])
        self.assertIn("pkill", new_caps[0]["args"][-1])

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
        mock_slow = self._create_mock_codex("ok", sleep_sec=2.0)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
