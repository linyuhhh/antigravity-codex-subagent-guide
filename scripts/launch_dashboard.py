#!/usr/bin/env python3
"""Cross-platform launcher for Codex Relay Dashboard standalone web UI (Windows / Linux / Muse)."""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import webbrowser


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 Codex 调度台本机 Web 控制台（127.0.0.1）")
    parser.add_argument("--port", type=int, default=18799, help="本地监听端口（默认 18799）")
    parser.add_argument("--open", action="store_true", help="启动后尝试自动打开默认浏览器")
    args = parser.parse_args()

    node = shutil.which("node")
    if not node:
        print("ERROR: 未找到 node（需要 Node.js >= 20）", file=sys.stderr)
        return 1

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    server_mjs = repo_root / "plugin" / "agy-codex-relay-dashboard" / "sidecars" / "relay_dashboard" / "server.mjs"
    if not server_mjs.is_file():
        print(f"ERROR: 未找到 {server_mjs}", file=sys.stderr)
        return 1

    env = os.environ.copy()
    env["CODEX_RELAY_SCRIPTS_DIR"] = str(repo_root / "scripts")
    env["NODE_USE_ENV_PROXY"] = "0"

    url = f"http://127.0.0.1:{args.port}/"
    print(f"Starting Codex 调度台 at {url} ...", flush=True)
    if args.open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    return subprocess.call([node, "--max-old-space-size=128", str(server_mjs), "--port", str(args.port)], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
