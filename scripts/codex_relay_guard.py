#!/usr/bin/env python3
"""
codex_relay_guard.py
--------------------
中转站 Codex CLI（兼容 0.177.4 ~ 0.180+）高并发 & 云端可重启环境守护脚本：
  - 本地轮数估计（rollout-*.jsonl 三级兼容，不能替代服务端判卷）
  - 20 并发“进行中”三重判定 + 跨重启 boot_id 校验（彻底消灭云端重启 PID 复用误判）
  - 单 thread_id 操作系统级原子文件锁（杜绝多路并发抢跑同一个旧会话）
  - 共享总并发槽位规划（plan：进行中占用 + 回补优先 + 剩余开新，错峰抖动）
  - 云端重启灾后恢复（recover：清理旧 boot_id 僵尸锁，按易救优先级输出恢复队列）
  - 全局 429 / 403 / 401 熔断器 + 断裂工具会话防死循环黑名单（UNRECOVERABLE）

纯 Python 3 标准库实现，零第三方依赖，支持 Windows / macOS / Linux（含云端容器）。
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import tempfile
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

# 疑似密钥/凭据/示例凭据/接口认证头特征（中转站不区分真假示例，仅本地预警，绝不打印匹配原文）
# 先用极快字面量锚点预筛，再对命中的行先还原 JSON 转义引号 \" 后跑无回溯正则，避免拖慢扫描且杜绝 JSON 转义盲区
SECRET_FAST_ANCHORS_LOWER = (
    "sk-",
    "sk_",
    "pk_live_",
    "pk_test_",
    "rk_live_",
    "rk_test_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "hf_",
    "whsec_",
    "shpat_",
    "experimental_bearer_token",
    "authorization",
    "x-api-key",
    "x-auth-token",
    "cookie",
    "bearer ",
    "basic ",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "xoxr-",
    "xoxs-",
    "glpat-",
    "npm_",
    "://",
    "api_key",
    "api-key",
    "access_token",
    "refresh_token",
    "client_secret",
    "auth_token",
    "secret_key",
    "private_key",
    "app_secret",
    "bot_token",
    "webhook_secret",
    "db_pass",
    "password",
    "passwd",
    "ssh-rsa ",
    "ssh-ed25519 ",
)

SECRET_FAST_ANCHORS_CASE = (
    "AKIA",
    "AIza",
    "eyJ",
    "SG.",
    "PRIVATE KEY-----",
)

SECRET_PATTERNS = [
    re.compile(r"\b[spr]k[-_](?:proj[-_]|ant[-_]|live[-_]|test[-_]|admin[-_])?[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bAuthorization[ \t]*['\"]?[ \t]*[:=][ \t]*['\"]?(?:Bearer|Basic|Token|ApiKey|Digest|AWS4-HMAC-SHA256)[ \t]+[^\s'\"\\,;}{]{4,}", re.IGNORECASE),
    re.compile(r"\bBearer[ \t]+[A-Za-z0-9._/+=-]{10,}", re.IGNORECASE),
    re.compile(r"\bBasic[ \t]+[A-Za-z0-9+/]{12,}={0,2}\b"),
    re.compile(r"\b(?:X-API-Key|X-Auth-Token|Api-Key)[ \t]*['\"]?[ \t]*[:=][ \t]*['\"]?[A-Za-z0-9._/+=-]{8,}", re.IGNORECASE),
    re.compile(r"\b(?:Cookie|Set-Cookie)[ \t]*['\"]?[ \t]*[:=][ \t]*['\"]?[A-Za-z0-9_.-]{2,32}=[A-Za-z0-9._/+=-]{12,}", re.IGNORECASE),
    re.compile(r"experimental_bearer_token[ \t]*=[ \t]*['\"][^'\"]{6,}['\"]"),
    re.compile(r"-----BEGIN [A-Z0-9 ]{0,24}PRIVATE KEY-----"),
    re.compile(r"\bssh-(?:rsa|ed25519|dss)[ \t]+AAAA[A-Za-z0-9+/=]{24,}"),
    re.compile(r"\b(?:https?|ftps?|sftp|wss?|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp|amqps)://[A-Za-z0-9._%+-]{1,64}:[^\s@'\"\\]{4,128}@", re.IGNORECASE),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|auth[_-]?token|secret[_-]?key|private[_-]?key|app[_-]?secret|bot[_-]?token|webhook[_-]?secret|db[_-]?pass(?:word)?|passwd|password)[ \t]*['\"]?[ \t]*[:=][ \t]*['\"]?(?!(?:None|null|true|false|undefined|self\.|this\.|os\.|env\.|process\.|config\.|cfg\.|args\.|params\.|req\.|res\.|(?-i:[a-z_][a-z0-9_]*\.[A-Za-z_][A-Za-z0-9_.]*(?:$|[\s,;&}]))|(?-i:[A-Z][A-Z0-9_]{3,}(?:['\"]|$|[\s,;&}]))))[A-Za-z0-9._/+=-]{10,128}(?:['\"]|(?=$|[\s,;&}]))",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:xox[baprs]-[A-Za-z0-9-]{16,}|glpat-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{16,}|shpat_[A-Za-z0-9]{16,}|SG\.[A-Za-z0-9._-]{20,})\b"),
]


# 429 / 403 / 401 / 不可恢复的工具断裂历史 错误特征
RE_429 = re.compile(
    r"(?:http\s*429|\b429\b|too many requests|rate[_ -]?limit|response_too_many_failed_attempts"
    r"|quota[_ -]?exceeded|daily[_ -]?limit|concurrency[_ -]?limit|每日额度|额度已用尽|并发上限|并发已满|请求过于频繁"
    r"|临时请求保护|本次请求暂时受限|避免连续取消或重复发送|temporary[_ -]?request[_ -]?protection)",
    re.IGNORECASE,
)
RE_403_401 = re.compile(
    r"(?:http\s*40[13]|\b403\s*forbidden\b|\b401\s*unauthorized\b|永久停用|account\s+(?:is\s+|has\s+been\s+)?disabled|invalid[_ ]api[_ ]key|authentication failed"
    r"|(?:403|forbidden|unsupported|not\s+supported|不支持|拒绝|不可用)[^\n]{0,80}codex[-_ ]?auto[-_ ]?review"
    r"|codex[-_ ]?auto[-_ ]?review[^\n]{0,80}(?:403|forbidden|unsupported|not\s+supported|不支持|拒绝|不可用))",
    re.IGNORECASE,
)
RE_403_AUTO_REVIEW = re.compile(
    r"(?:codex[-_ ]?auto[-_ ]?review|自动审批|approvals_reviewer)",
    re.IGNORECASE,
)
RE_403_SESSION_BLOCKED = re.compile(
    r"(?:该会话已被安全策略屏蔽|会话已被.*(?:安全策略|策略)?屏蔽|请新开会话继续|不影响你的其他会话|session.*(?:blocked|shielded|restricted).*policy)",
    re.IGNORECASE,
)
RE_INTERNAL_PROJECT_BLOCKED = re.compile(
    r"(?:检测到企业内部项目|企业内网系统|明确的工作项目特征|停止使用受影响的会话.*清理项目后再新开|internal[_ -]?enterprise[_ -]?project"
    r"|检测到专有版权声明|专有版权声明|专有版权文件|Proprietary copyright notice detected|proprietary copyright notice|本会话无法采用，已停止以节省配额)",
    re.IGNORECASE,
)
RE_REASONING_OR_CONTEXT_BROKEN = re.compile(
    r"(?:missing reasoning|reasoning.*missing|invalid_encrypted_content|encrypted_content.*(?:missing|invalid)|推理缺失|上下文接续失败|previous_response_id.*not found|context.*(?:rewrite|rewritten|corrupted))",
    re.IGNORECASE,
)
RE_UNRECOVERABLE_HISTORY = re.compile(
    r"(?:no tool output found for function call|missing tool[_ ]?output|unmatched tool call|tool_call_id.*not found|工具执行结果缺失|不支持上下文压缩|context_length_exceeded)",
    re.IGNORECASE,
)
RE_SUBAGENT_PARENT_REQUIRED = re.compile(
    r"(?:sub-?agent.*(?:not loaded|cannot.*resume|parent)|multi-?agent.*sub-?agent|resume.*parent.*(?:session|thread)|子代理.*父会话|先恢复父会话)",
    re.IGNORECASE,
)
RE_CAPPED_100 = re.compile(
    r"(?:已达\s*(?:80|95|100)\s*(?:次|轮|助手轮)?上限|(?:80\s*(?:助手)?轮|95\s*次调用|100\s*次)上限"
    r"|单会话上限.*(?:80|95)|max_requests_per_session|assistant_turns_limit)",
    re.IGNORECASE,
)
RE_RELAY_SECRET_ERROR = re.compile(
    r"(?:疑似真实密钥|疑似密钥|检测到密钥|登录凭据|接口认证头|敏感违规|私钥/凭据|密钥前置拦截|前置拦截.*400|400.*密钥前置|secret_preflight"
    r"|请求已拦截(?:[，,]?\s*未转发)?|疑似\s*authorization\s*认证头|认证头或凭据|凭据字段|移除或脱敏后重试)",
    re.IGNORECASE,
)
RE_COPYLEFT_LICENSE = re.compile(
    r"(?:\bGNU\s+(?:Affero\s+|Lesser\s+|Library\s+)?General\s+Public\s+License\b"
    r"|\b(?:A|L)?GPL(?:[-_\s]?v?[23](?:\.0|\.1)?(?:\+|-only|-or-later)?)?\b)",
    re.IGNORECASE,
)
RE_ENV_KEY_CFG = re.compile(r"^\s*env_key\s*=\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]", re.MULTILINE)
RE_MISSING_ENV = re.compile(r"Missing environment variable:\s*([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)

CACHE_SCHEMA_VERSION = 20
# 站方基础下限为 15 轮；新规明确禁止“机械凑轮/空转无推进”，因此自动判定下限恒封顶在 15 轮，绝不对已正常结束会话强行凑轮。
ASSISTANT_FLOOR = 15
# 2027-01-01 站方公告：单会话上限调整为 80 助手轮 / 95 次调用（assistant_turns_limit），提前至 68 轮触发交接预警留足安全余量。
DEFAULT_HANDOFF_ROUNDS = 68
DEFAULT_HANDOFF_TOKENS = 180000
REVIEWABLE_INTERRUPTED_TAIL_KINDS = ("completion_error", "error_event", "copy_conflict", "incomplete_reply", "open_turn", "open_after_message")


def _parse_toml_minimal(text: str) -> dict[str, Any]:
    """Zero-dependency TOML parser (uses stdlib tomllib on Python 3.11+, safe subset fallback on 3.10)."""
    try:
        import tomllib  # type: ignore[import-not-found]
        return tomllib.loads(text)
    except Exception:
        pass
    root: dict[str, Any] = {}
    cur = root
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and "]" in line:
            sec = line[1:line.index("]")].strip()
            parts = [p.strip().strip('"').strip("'") for p in sec.split(".") if p.strip()]
            cur = root
            for part in parts:
                nxt = cur.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[part] = nxt
                cur = nxt
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().strip('"').strip("'")
        v = v.strip()
        if v.startswith('"') and '"' in v[1:]:
            val: Any = v[1:v.index('"', 1)]
        elif v.startswith("'") and "'" in v[1:]:
            val = v[1:v.index("'", 1)]
        else:
            v = v.split("#", 1)[0].strip()
            low = v.lower()
            if low == "true":
                val = True
            elif low == "false":
                val = False
            else:
                try:
                    val = int(v)
                except ValueError:
                    val = v
        cur[k] = val
    return root


def effective_min_rounds(requested: int, enforce_min_rounds: bool = False) -> int:
    _ = enforce_min_rounds  # 保留参数签名兼容旧调用，已禁用高于 15 轮的强制凑轮
    req = max(1, int(requested))
    return min(req, ASSISTANT_FLOOR)


def get_configured_model(codex_home: str | None) -> str:
    """只读读取 config.toml 顶层 model 字段（用于 resume 前校验，防止会话中途切换模型导致未通过）。"""
    cfg_path = resolve_codex_home(codex_home) / "config.toml"
    if not cfg_path.is_file():
        return ""
    try:
        cfg = _parse_toml_minimal(cfg_path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return ""
    return str(cfg.get("model") or "").strip()


def detect_copyleft_license(workdir: str | pathlib.Path) -> str | None:
    """快速只读检测项目顶层是否声明 GPL / AGPL / LGPL 开源许可（命中后站方判『开源许可限制，不予采用』且仍扣额度）。"""
    root = pathlib.Path(workdir).expanduser()
    if not root.is_dir():
        return None

    def _classify_match(text: str) -> str | None:
        m = RE_COPYLEFT_LICENSE.search(text)
        if not m:
            return None
        tok = m.group(0).upper()
        if "AFFERO" in tok or "AGPL" in tok:
            return "AGPL"
        if "LESSER" in tok or "LIBRARY" in tok or "LGPL" in tok:
            return "LGPL"
        return "GPL"

    for name in ("LICENSE", "LICENSE.txt", "LICENSE.md", "COPYING", "COPYING.txt", "COPYING.md", "COPYING.LESSER"):
        p = root / name
        if p.is_file():
            try:
                head = p.read_text(encoding="utf-8", errors="ignore")[:8192]
            except OSError:
                continue
            hit = _classify_match(head)
            if hit:
                return hit

    pkg = root / "package.json"
    if pkg.is_file():
        try:
            obj = json.loads(pkg.read_text(encoding="utf-8", errors="ignore")[:32768])
            if isinstance(obj, dict):
                lic = obj.get("license")
                lic_str = lic.get("type", "") if isinstance(lic, dict) else str(lic or "")
                hit = _classify_match(lic_str)
                if hit:
                    return hit
        except Exception:
            pass

    for meta_name in ("pyproject.toml", "Cargo.toml"):
        mp = root / meta_name
        if mp.is_file():
            try:
                txt = mp.read_text(encoding="utf-8", errors="ignore")[:16384]
            except OSError:
                continue
            for line in txt.splitlines():
                if "license" in line.lower():
                    hit = _classify_match(line)
                    if hit:
                        return hit
    return None


def check_dotenv_not_gitignored(workdir: str | pathlib.Path) -> bool:
    """检查工作区是否存在未被 .gitignore 排除的 .env 文件（对齐站方规则：密钥放 .env 并用 .gitignore 排除）。"""
    root = pathlib.Path(workdir).expanduser()
    if not (root / ".env").is_file():
        return False
    gi = root / ".gitignore"
    if not gi.is_file():
        return True
    try:
        lines = [ln.strip() for ln in gi.read_text(encoding="utf-8", errors="ignore").splitlines()]
    except OSError:
        return True
    for ln in lines:
        if not ln or ln.startswith("#"):
            continue
        cleaned = ln.lstrip("/")
        if cleaned in (".env", ".env*", "*.env", ".env.*"):
            return False
    return True


def find_missing_config_env_keys(codex_home: str | None, env: dict[str, str]) -> list[str]:
    """仅只读检查 config.toml 声明的 env_key 变量名是否存在于当前环境（绝不读取或输出任何密钥值）。"""
    cfg = resolve_codex_home(codex_home) / "config.toml"
    if not cfg.exists():
        return []
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    missing: list[str] = []
    for name in RE_ENV_KEY_CFG.findall(text):
        if not env.get(name):
            if name not in missing:
                missing.append(name)
    return missing

_CACHED_BOOT_ID: str | None = None


def get_boot_id() -> str:
    """获取当前系统/云端容器开机唯一标识（每次重启 100% 变化，彻底防 PID 复用）。"""
    global _CACHED_BOOT_ID
    if _CACHED_BOOT_ID is not None:
        return _CACHED_BOOT_ID

    # 允许测试或云端编排器通过环境变量显式注入
    env_boot = os.environ.get("CODEX_GUARD_BOOT_ID")
    if env_boot:
        _CACHED_BOOT_ID = env_boot.strip()
        return _CACHED_BOOT_ID

    # Linux / 云端容器：内核每次启动生成唯一 UUID
    linux_boot = pathlib.Path("/proc/sys/kernel/random/boot_id")
    if linux_boot.exists():
        try:
            val = linux_boot.read_text(encoding="utf-8").strip()
            if val:
                _CACHED_BOOT_ID = val
                return _CACHED_BOOT_ID
        except Exception:
            pass

    # Windows：优先零子进程 Win32 NtQuerySystemInformation(SystemTimeOfDayInformation)，毫秒级永不超时
    if os.name == "nt":
        try:
            import ctypes
            import datetime

            buf = (ctypes.c_int64 * 6)()
            status = ctypes.windll.ntdll.NtQuerySystemInformation(
                3, ctypes.byref(buf), ctypes.sizeof(buf), None
            )
            if status == 0 and buf[0] > 0:
                dt = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(
                    microseconds=int(buf[0]) // 10
                )
                _CACHED_BOOT_ID = f"win-utc:{dt.replace(microsecond=0).isoformat()}"
                return _CACHED_BOOT_ID
        except Exception:
            pass
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('o')",
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
            val = (res.stdout or "").strip()
            if val:
                _CACHED_BOOT_ID = f"win:{val}"
                return _CACHED_BOOT_ID
        except Exception:
            pass

    # macOS 兜底：kern.boottime
    try:
        res = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=4)
        val = (res.stdout or "").strip()
        if val:
            _CACHED_BOOT_ID = f"mac:{val}"
            return _CACHED_BOOT_ID
    except Exception:
        pass

    _CACHED_BOOT_ID = f"fallback:{os.uname().nodename if hasattr(os, 'uname') else 'host'}"
    return _CACHED_BOOT_ID


def _parse_win_boot_epoch(boot_id: str) -> float | None:
    """将 win: / win-utc: 格式开机时间统一转为 UTC Unix 秒。"""
    import datetime

    raw = str(boot_id or "").strip()
    if raw.startswith("win-utc:"):
        iso = raw[len("win-utc:") :]
    elif raw.startswith("win:"):
        iso = raw[len("win:") :]
    else:
        return None
    iso = re.sub(r"(\.\d{6})\d+", r"\1", iso)
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def is_same_boot(recorded_boot: str | None, current_boot: str | None = None) -> bool:
    """判断两个 boot_id 是否属于同一次开机；探活降级 fallback 绝不误判重启，并兼容 Windows CIM/Win32 两种格式。"""
    rec = str(recorded_boot or "").strip()
    cur = str(current_boot if current_boot is not None else get_boot_id()).strip()
    if not rec or not cur:
        return True
    if rec.startswith("fallback:") or cur.startswith("fallback:"):
        return True
    if rec == cur:
        return True
    t_rec = _parse_win_boot_epoch(rec)
    t_cur = _parse_win_boot_epoch(cur)
    if t_rec is not None and t_cur is not None:
        return abs(t_rec - t_cur) <= 120.0
    return False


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


ACCOUNT_REGISTRY_VERSION = 1
_RE_VALID_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RE_ENV_KEY_LINE = re.compile(r'^(\s*env_key\s*=\s*)(["\'])([A-Za-z_][A-Za-z0-9_]*)\2(.*)$', re.MULTILINE)


def _is_isolated_account_home(home: pathlib.Path) -> bool:
    try:
        resolved = home.resolve()
        return resolved.parent.name == "accounts" and resolved.parent.parent.name == "relay_guard"
    except OSError:
        return False


def resolve_shared_base_home(codex_home: str | pathlib.Path | None) -> pathlib.Path:
    """Resolve the shared base CODEX_HOME root (maps isolated accounts/acct_* back to base_home)."""
    p = resolve_codex_home(str(codex_home) if codex_home is not None else None).resolve()
    if _is_isolated_account_home(p):
        return p.parent.parent.parent
    return p


def account_registry_path(base_home: str | pathlib.Path | None) -> pathlib.Path:
    return resolve_codex_home(str(base_home) if base_home is not None else None) / "relay_guard" / "account_registry.json"


def _atomic_write_json_safe(path: pathlib.Path, data: dict[str, Any]) -> None:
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


def _read_active_provider_details(codex_home: str | pathlib.Path | None) -> dict[str, Any]:
    """Read active provider metadata from config.toml (returns env_key name only; inline bearer never persisted/logged)."""
    home = resolve_codex_home(str(codex_home) if codex_home is not None else None)
    cfg_path = home / "config.toml"
    if not cfg_path.is_file():
        return {"provider": "", "base_url": "", "env_key": "", "inline_bearer": ""}
    try:
        cfg = _parse_toml_minimal(cfg_path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return {"provider": "", "base_url": "", "env_key": "", "inline_bearer": ""}

    provider = str(cfg.get("model_provider") or "").strip()
    providers_map = cfg.get("model_providers") if isinstance(cfg.get("model_providers"), dict) else {}
    pcfg: dict[str, Any] = {}
    if provider and isinstance(providers_map.get(provider), dict):
        pcfg = providers_map[provider]
    elif providers_map:
        for pname, cand in providers_map.items():
            if isinstance(cand, dict) and (cand.get("env_key") or cand.get("experimental_bearer_token")):
                provider = str(pname).strip()
                pcfg = cand
                break

    return {
        "provider": provider,
        "base_url": str(pcfg.get("base_url") or "").strip(),
        "env_key": str(pcfg.get("env_key") or "").strip(),
        "inline_bearer": str(pcfg.get("experimental_bearer_token") or "").strip(),
    }


def read_active_provider_config(codex_home: str | pathlib.Path | None) -> dict[str, str]:
    """Sanitized active provider metadata (never includes any credential value)."""
    raw = _read_active_provider_details(codex_home)
    return {
        "provider": raw["provider"],
        "base_url": raw["base_url"],
        "env_key": raw["env_key"],
    }


def compute_account_id(provider: str, base_url: str, key_value: str) -> str:
    """One-way short account fingerprint (never reversible, never collides with secret patterns)."""
    material = f"codex-acct-v1\0{provider.strip().lower()}\0{base_url.strip().lower()}\0{key_value.strip()}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
    return f"acct_{digest}"


def _has_existing_rollouts(home: pathlib.Path) -> bool:
    sdir = home / "sessions"
    if not sdir.is_dir():
        return False
    try:
        return next(sdir.rglob("*.jsonl"), None) is not None
    except OSError:
        return False


def load_account_registry(base_home: str | pathlib.Path | None) -> dict[str, Any]:
    rp = account_registry_path(base_home)
    if not rp.is_file():
        return {"version": ACCOUNT_REGISTRY_VERSION, "primary_account_id": "", "active_account_id": "", "accounts": {}}
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
            data.setdefault("version", ACCOUNT_REGISTRY_VERSION)
            data.setdefault("primary_account_id", "")
            data.setdefault("active_account_id", "")
            return data
    except (OSError, ValueError):
        pass
    return {"version": ACCOUNT_REGISTRY_VERSION, "primary_account_id": "", "active_account_id": "", "accounts": {}}


def save_account_registry(base_home: str | pathlib.Path | None, reg: dict[str, Any]) -> None:
    rp = account_registry_path(base_home)
    reg["version"] = ACCOUNT_REGISTRY_VERSION
    _atomic_write_json_safe(rp, reg)


def _rewrite_config_env_key(cfg_text: str, new_env_key: str) -> str:
    if not _RE_VALID_ENV_NAME.fullmatch(new_env_key):
        raise ValueError(f"非法环境变量名: {new_env_key}")
    if _RE_ENV_KEY_LINE.search(cfg_text):
        return _RE_ENV_KEY_LINE.sub(rf'\g<1>"{new_env_key}"\g<4>', cfg_text, count=1)
    return cfg_text


def _sync_account_templates(
    src_home: pathlib.Path,
    dst_home: pathlib.Path,
    *,
    env_key_override: str | None = None,
) -> list[str]:
    """Copy ONLY clean config/rule templates (config.toml & AGENTS.md); NEVER sessions/sqlite/auth/relay_guard."""
    dst_home.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(dst_home, 0o700)
        except OSError:
            pass
    (dst_home / "sessions").mkdir(parents=True, exist_ok=True)

    synced: list[str] = []
    src_cfg = src_home / "config.toml"
    dst_cfg = dst_home / "config.toml"
    if src_cfg.is_file():
        need_cfg = (not dst_cfg.is_file()) or bool(env_key_override)
        if not need_cfg:
            try:
                src_env = read_active_provider_config(src_home).get("env_key", "")
                dst_env = read_active_provider_config(dst_home).get("env_key", "")
                if src_env == dst_env and src_cfg.stat().st_mtime > dst_cfg.stat().st_mtime + 1.0:
                    need_cfg = True
            except OSError:
                pass
        if need_cfg:
            text = src_cfg.read_text(encoding="utf-8", errors="ignore")
            if env_key_override:
                text = _rewrite_config_env_key(text, env_key_override)
            dst_cfg.write_text(text, encoding="utf-8")
            if os.name != "nt":
                try:
                    os.chmod(dst_cfg, 0o600)
                except OSError:
                    pass
            synced.append("config.toml")

    src_agents = src_home / "AGENTS.md"
    dst_agents = dst_home / "AGENTS.md"
    if src_agents.is_file():
        try:
            if (not dst_agents.is_file()) or (src_agents.stat().st_mtime > dst_agents.stat().st_mtime + 1.0):
                shutil.copy2(src_agents, dst_agents)
                synced.append("AGENTS.md")
        except OSError:
            pass

    return synced


def list_registered_account_homes(base_home: str | pathlib.Path | None) -> list[dict[str, Any]]:
    reg = load_account_registry(base_home)
    out: list[dict[str, Any]] = []
    active_id = str(reg.get("active_account_id") or "")
    for aid, info in reg.get("accounts", {}).items():
        if not isinstance(info, dict):
            continue
        item = dict(info)
        item["account_id"] = aid
        item["is_active"] = (aid == active_id)
        out.append(item)
    return out


def rebind_key_to_account(
    base_codex_home: str | pathlib.Path | None,
    target_selector: str,
    env: dict[str, str] | None = None,
    *,
    label: str = "",
    env_key_override: str | None = None,
) -> dict[str, Any]:
    """
    Bind the current environment API key fingerprint to an EXISTING account directory (same-account key rotation).
    - Keeps all existing sessions/relay_guard state in target_home untouched.
    - Preserves previous key fingerprints pointing to target_home as aliases so switching back to either key works.
    - Never persists or prints raw secret values.
    """
    env_map = env if env is not None else os.environ
    base = resolve_shared_base_home(base_codex_home)
    reg = load_account_registry(base)
    accounts: dict[str, Any] = reg["accounts"]

    sel = str(target_selector or "").strip()
    if not sel:
        raise ValueError("必须指定目标账号 (--bind-to)")

    matched_id = ""
    if sel in accounts:
        matched_id = sel
    else:
        for aid, info in accounts.items():
            if isinstance(info, dict) and str(info.get("label") or "").strip().lower() == sel.lower():
                matched_id = aid
                break
        if not matched_id and sel.lower() == "primary" and reg.get("primary_account_id") in accounts:
            matched_id = str(reg["primary_account_id"])
    if not matched_id:
        raise KeyError(f"未找到可绑定的已有账号: {sel}")

    target_rec = accounts[matched_id]
    target_home = pathlib.Path(str(target_rec["codex_home"])).resolve()
    target_is_primary = bool(target_rec.get("is_primary", False)) or (target_home == base)
    target_label = label.strip()[:48] if (label and label.strip()) else str(target_rec.get("label") or matched_id)

    pinfo = _read_active_provider_details(base)
    provider = pinfo["provider"]
    base_url = pinfo["base_url"]
    effective_env_key = (env_key_override or "").strip() or pinfo["env_key"]
    if env_key_override and not _RE_VALID_ENV_NAME.fullmatch(effective_env_key):
        raise ValueError(f"非法环境变量名: {effective_env_key}")

    key_material = str(env_map.get(effective_env_key) or "").strip() if effective_env_key else ""
    if not key_material and not effective_env_key and pinfo["inline_bearer"]:
        key_material = pinfo["inline_bearer"]
    if not key_material:
        raise ValueError(f"当前环境变量缺少 {effective_env_key or 'API_KEY'}，无法绑定新密钥指纹")

    acct_id = compute_account_id(provider, base_url, key_material)
    key_material = ""

    now = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    prev_active = str(reg.get("active_account_id") or "")
    prev_home = str(accounts.get(prev_active, {}).get("codex_home") or "") if prev_active in accounts else ""

    # Preserve earlier key pointing to the same target_home as a non-conflicting alias
    if matched_id != acct_id and matched_id in accounts:
        old_lbl = str(accounts[matched_id].get("label") or "")
        if old_lbl.lower() == target_label.lower():
            accounts[matched_id]["label"] = f"{target_label}_prev_key"[:48]

    existing_same = accounts.get(acct_id) if isinstance(accounts.get(acct_id), dict) else {}
    accounts[acct_id] = {
        "codex_home": str(target_home),
        "label": target_label,
        "is_primary": target_is_primary,
        "provider": provider,
        "env_key": effective_env_key,
        "first_seen_at": float(existing_same.get("first_seen_at") or now),
        "first_seen_str": str(existing_same.get("first_seen_str") or now_str),
        "last_seen_at": now,
        "last_seen_str": now_str,
        "rebound_from": matched_id if matched_id != acct_id else "",
    }
    if target_is_primary:
        reg["primary_account_id"] = acct_id
    reg["active_account_id"] = acct_id
    save_account_registry(base, reg)

    synced: list[str] = []
    if target_home != base:
        synced = _sync_account_templates(base, target_home, env_key_override=env_key_override)

    switched = bool(prev_active and prev_active != acct_id and prev_home and pathlib.Path(prev_home).resolve() != target_home)
    return {
        "effective_home": str(target_home),
        "base_home": str(base),
        "isolated": target_home != base,
        "account_id": acct_id,
        "label": target_label,
        "switched": switched,
        "created": False,
        "rebound": True,
        "rebound_target": matched_id,
        "previous_account_id": prev_active if switched else "",
        "previous_home": prev_home if switched else "",
        "env_key": effective_env_key,
        "synced_files": synced,
        "reason": "rebound_to_existing",
    }


def resolve_effective_codex_home(
    base_codex_home: str | pathlib.Path | None,
    env: dict[str, str] | None = None,
    *,
    auto_create: bool = False,
    force_new_if_unregistered_and_nonempty: bool = False,
    label: str = "",
    env_key_override: str | None = None,
    account_selector: str | None = None,
    disable_isolation: bool = False,
) -> dict[str, Any]:
    """
    Resolve the effective isolated CODEX_HOME for the currently active API key fingerprint.
    - Guarantees zero raw secret persistence/logging.
    - Keeps primary/existing account on base_codex_home; any new key automatically gets an isolated
      <base>/relay_guard/accounts/acct_<12hex>/ directory with clean config.toml + AGENTS.md and empty sessions/.
    - Switching back to a previously seen key seamlessly resolves back to its original CODEX_HOME.
    """
    env_map = env if env is not None else os.environ
    base = resolve_codex_home(str(base_codex_home) if base_codex_home is not None else None).resolve()

    if disable_isolation or _is_isolated_account_home(base):
        is_iso = _is_isolated_account_home(base)
        return {
            "effective_home": str(base),
            "base_home": str(base),
            "isolated": is_iso,
            "account_id": base.name if is_iso else "",
            "label": base.name if is_iso else "",
            "switched": False,
            "created": False,
            "previous_account_id": "",
            "previous_home": "",
            "env_key": read_active_provider_config(base).get("env_key", ""),
            "synced_files": [],
            "reason": "already_isolated" if is_iso else "isolation_disabled",
        }

    reg = load_account_registry(base)
    accounts: dict[str, Any] = reg["accounts"]

    if account_selector:
        sel = account_selector.strip()
        matched_id = ""
        if sel in accounts:
            matched_id = sel
        else:
            for aid, info in accounts.items():
                if isinstance(info, dict) and str(info.get("label") or "").strip().lower() == sel.lower():
                    matched_id = aid
                    break
            if not matched_id and sel.lower() == "primary" and reg.get("primary_account_id") in accounts:
                matched_id = str(reg["primary_account_id"])
        if not matched_id:
            raise KeyError(f"未找到已注册账号: {sel}")
        rec = accounts[matched_id]
        target = pathlib.Path(rec["codex_home"]).resolve()
        synced: list[str] = []
        if auto_create and target != base:
            synced = _sync_account_templates(base, target)
        return {
            "effective_home": str(target),
            "base_home": str(base),
            "isolated": target != base,
            "account_id": matched_id,
            "label": str(rec.get("label") or matched_id),
            "switched": False,
            "created": False,
            "previous_account_id": "",
            "previous_home": "",
            "env_key": str(rec.get("env_key") or ""),
            "synced_files": synced,
            "reason": "explicit_account_selector",
        }

    pinfo = _read_active_provider_details(base)
    provider = pinfo["provider"]
    base_url = pinfo["base_url"]
    cfg_env_key = pinfo["env_key"]
    effective_env_key = (env_key_override or "").strip() or cfg_env_key
    if env_key_override and not _RE_VALID_ENV_NAME.fullmatch(effective_env_key):
        raise ValueError(f"非法环境变量名: {effective_env_key}")

    key_material = ""
    if effective_env_key:
        key_material = str(env_map.get(effective_env_key) or "").strip()
    if not key_material and not env_key_override and accounts:
        # Support accounts registered with distinct env_key names (check active account first)
        cand_ids = ([str(reg.get("active_account_id"))] if reg.get("active_account_id") in accounts else []) + [
            aid for aid in accounts if aid != reg.get("active_account_id")
        ]
        for aid in cand_ids:
            aenv = str(accounts[aid].get("env_key") or "").strip()
            if aenv and aenv != effective_env_key and str(env_map.get(aenv) or "").strip():
                effective_env_key = aenv
                key_material = str(env_map.get(aenv) or "").strip()
                break
    if not key_material and not effective_env_key and pinfo["inline_bearer"]:
        key_material = pinfo["inline_bearer"]

    if not key_material:
        active_id = str(reg.get("active_account_id") or "")
        if not env_key_override and not auto_create and active_id and active_id in accounts:
            rec = accounts[active_id]
            target = pathlib.Path(rec["codex_home"]).resolve()
            return {
                "effective_home": str(target),
                "base_home": str(base),
                "isolated": target != base,
                "account_id": active_id,
                "label": str(rec.get("label") or active_id),
                "switched": False,
                "created": False,
                "previous_account_id": "",
                "previous_home": "",
                "env_key": str(rec.get("env_key") or effective_env_key),
                "synced_files": [],
                "reason": "active_account_fallback_no_key_in_env",
            }
        return {
            "effective_home": str(base),
            "base_home": str(base),
            "isolated": False,
            "account_id": "",
            "label": "",
            "switched": False,
            "created": False,
            "previous_account_id": "",
            "previous_home": "",
            "env_key": effective_env_key,
            "synced_files": [],
            "reason": "no_key_in_env",
        }

    acct_id = compute_account_id(provider, base_url, key_material)
    key_material = ""  # Drop reference immediately

    now = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    prev_id = str(reg.get("active_account_id") or "")
    prev_home = str(accounts.get(prev_id, {}).get("codex_home") or "") if prev_id in accounts else ""

    # Case 1: Already registered account (same account or switching back to an earlier account)
    if acct_id in accounts:
        rec = accounts[acct_id]
        target = pathlib.Path(rec["codex_home"]).resolve()
        switched = bool(prev_id and prev_id != acct_id)
        synced = []
        if auto_create:
            if target != base:
                synced = _sync_account_templates(base, target, env_key_override=env_key_override)
            rec["last_seen_at"] = now
            rec["last_seen_str"] = now_str
            if label and label.strip():
                rec["label"] = label.strip()[:48]
            if effective_env_key:
                rec["env_key"] = effective_env_key
            reg["active_account_id"] = acct_id
            save_account_registry(base, reg)
        return {
            "effective_home": str(target),
            "base_home": str(base),
            "isolated": target != base,
            "account_id": acct_id,
            "label": str(rec.get("label") or acct_id),
            "switched": switched,
            "created": False,
            "previous_account_id": prev_id if switched else "",
            "previous_home": prev_home if switched else "",
            "env_key": effective_env_key,
            "synced_files": synced,
            "reason": "switched_to_existing" if switched else "matched_existing",
        }

    # Case 2: Unregistered key in read-only mode
    if not auto_create:
        if not accounts:
            return {
                "effective_home": str(base),
                "base_home": str(base),
                "isolated": False,
                "account_id": acct_id,
                "label": "",
                "switched": False,
                "created": False,
                "previous_account_id": "",
                "previous_home": "",
                "env_key": effective_env_key,
                "synced_files": [],
                "reason": "uninitialized_readonly",
            }
        # Registry already belongs to another account: NEVER expose base_home sessions to a different key!
        iso_preview = (base / "relay_guard" / "accounts" / acct_id).resolve()
        return {
            "effective_home": str(iso_preview),
            "base_home": str(base),
            "isolated": True,
            "account_id": acct_id,
            "label": acct_id,
            "switched": bool(prev_id and prev_id != acct_id),
            "created": False,
            "previous_account_id": prev_id,
            "previous_home": prev_home,
            "env_key": effective_env_key,
            "synced_files": [],
            "reason": "unregistered_key_isolated_readonly",
        }

    # Case 3: Unregistered key in writable / auto-create mode
    if not accounts:
        if force_new_if_unregistered_and_nonempty and _has_existing_rollouts(base):
            # Preserve existing base_home sessions as legacy_primary and isolate the newly provided key immediately
            legacy_id = "legacy_primary"
            accounts[legacy_id] = {
                "codex_home": str(base),
                "label": "legacy_primary",
                "is_primary": True,
                "provider": provider,
                "env_key": cfg_env_key,
                "first_seen_at": now,
                "first_seen_str": now_str,
                "last_seen_at": now,
                "last_seen_str": now_str,
            }
            reg["primary_account_id"] = legacy_id
            prev_id = legacy_id
            prev_home = str(base)
        else:
            # First-time binding of current account to base_home
            accounts[acct_id] = {
                "codex_home": str(base),
                "label": (label.strip()[:48] if label and label.strip() else "primary"),
                "is_primary": True,
                "provider": provider,
                "env_key": effective_env_key,
                "first_seen_at": now,
                "first_seen_str": now_str,
                "last_seen_at": now,
                "last_seen_str": now_str,
            }
            reg["primary_account_id"] = acct_id
            reg["active_account_id"] = acct_id
            save_account_registry(base, reg)
            return {
                "effective_home": str(base),
                "base_home": str(base),
                "isolated": False,
                "account_id": acct_id,
                "label": accounts[acct_id]["label"],
                "switched": False,
                "created": False,
                "previous_account_id": "",
                "previous_home": "",
                "env_key": effective_env_key,
                "synced_files": [],
                "reason": "bound_primary",
            }

    # Create brand-new isolated CODEX_HOME for the new key
    iso_home = (base / "relay_guard" / "accounts" / acct_id).resolve()
    synced = _sync_account_templates(base, iso_home, env_key_override=env_key_override)
    new_label = label.strip()[:48] if (label and label.strip()) else f"acc{len(accounts) + 1}"
    accounts[acct_id] = {
        "codex_home": str(iso_home),
        "label": new_label,
        "is_primary": False,
        "provider": provider,
        "env_key": effective_env_key,
        "first_seen_at": now,
        "first_seen_str": now_str,
        "last_seen_at": now,
        "last_seen_str": now_str,
    }
    reg["active_account_id"] = acct_id
    save_account_registry(base, reg)
    return {
        "effective_home": str(iso_home),
        "base_home": str(base),
        "isolated": True,
        "account_id": acct_id,
        "label": new_label,
        "switched": True,
        "created": True,
        "previous_account_id": prev_id,
        "previous_home": prev_home,
        "env_key": effective_env_key,
        "synced_files": synced,
        "reason": "auto_isolated_new_account",
    }


def breaker_path(codex_home: str | None) -> pathlib.Path:
    return resolve_guard_dir(codex_home) / "circuit_breaker.json"


def unrecoverable_path(codex_home: str | None) -> pathlib.Path:
    return resolve_guard_dir(codex_home) / "unrecoverable.json"


def retry_counts_path(codex_home: str | None) -> pathlib.Path:
    return resolve_guard_dir(codex_home) / "retry_counts.json"


def _normalize_retry_entry(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return {
            "no_progress": int(raw.get("no_progress") or 0),
            "total_attempts": int(raw.get("total_attempts") or 0),
            "short_attempts": int(raw.get("short_attempts") or 0),
            "last_attempt_at": float(raw.get("last_attempt_at") or 0.0),
        }
    cnt = int(raw or 0)
    return {
        "no_progress": cnt,
        "total_attempts": cnt,
        "short_attempts": 0,
        "last_attempt_at": 0.0,
    }


def load_thread_retry_map(codex_home: str | None) -> dict[str, dict[str, Any]]:
    rp = retry_counts_path(codex_home)
    if not rp.exists():
        return {}
    try:
        loaded = json.loads(rp.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {str(k).lower(): _normalize_retry_entry(v) for k, v in loaded.items()}
    except Exception:
        pass
    return {}


def _save_thread_retry_map(codex_home: str | None, data: dict[str, Any]) -> None:
    rp = retry_counts_path(codex_home)
    rp.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=rp.parent, prefix="retry_counts_", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        for attempt in range(10):
            try:
                os.replace(tmp, rp)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def record_thread_resume_attempt(
    codex_home: str | None,
    thread_id: str,
    *,
    progressed: bool,
    was_closed_short: bool = False,
) -> dict[str, Any]:
    tid = thread_id.strip().lower()
    data = load_thread_retry_map(codex_home)
    entry = _normalize_retry_entry(data.get(tid))
    entry["total_attempts"] = int(entry["total_attempts"]) + 1
    entry["no_progress"] = 0 if progressed else (int(entry["no_progress"]) + 1)
    if was_closed_short:
        entry["short_attempts"] = int(entry["short_attempts"]) + 1
    entry["last_attempt_at"] = time.time()
    data[tid] = entry
    _save_thread_retry_map(codex_home, data)
    return entry


def bump_thread_retry(codex_home: str | None, thread_id: str) -> int:
    entry = record_thread_resume_attempt(codex_home, thread_id, progressed=False, was_closed_short=False)
    return int(entry["no_progress"])


def clear_thread_retry(codex_home: str | None, thread_id: str) -> None:
    tid = thread_id.strip().lower()
    data = load_thread_retry_map(codex_home)
    if tid in data:
        data.pop(tid, None)
        _save_thread_retry_map(codex_home, data)


def scan_cache_path(codex_home: str | None) -> pathlib.Path:
    return resolve_guard_dir(codex_home) / "scan_cache.json"


def lock_path(codex_home: str | None, thread_id: str) -> pathlib.Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", thread_id.strip())
    return resolve_guard_dir(codex_home) / f"lock_{safe}.json"


def detect_secret_hits(text: str) -> int:
    if not text:
        return 0
    low = text.lower()
    # 快速字面量预筛：绝大多数行直接 O(1) 跳过，零正则开销
    if not (
        any(a in low for a in SECRET_FAST_ANCHORS_LOWER)
        or any(a in text for a in SECRET_FAST_ANCHORS_CASE)
    ):
        return 0
    # 还原 JSON 行内的转义引号与空白符，彻底消灭 \" 导致的正则漏检盲区
    norm = (
        text.replace('\\"', '"')
        .replace("\\'", "'")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
    )
    return sum(1 for pat in SECRET_PATTERNS if pat.search(norm))


def load_scan_cache(codex_home: str | None) -> dict[str, Any]:
    cp = scan_cache_path(codex_home)
    if not cp.exists():
        return {"v": CACHE_SCHEMA_VERSION, "entries": {}}
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("v") == CACHE_SCHEMA_VERSION and isinstance(data.get("entries"), dict):
            return data
    except Exception:
        pass
    return {"v": CACHE_SCHEMA_VERSION, "entries": {}}


def save_scan_cache(codex_home: str | None, cache: dict[str, Any]) -> None:
    try:
        entries = cache.get("entries")
        if isinstance(entries, dict) and len(entries) > 4000:
            # 防止缓存无限膨胀，仅保留最近 3000 条
            trimmed = dict(sorted(entries.items(), key=lambda kv: kv[1].get("mtime", 0), reverse=True)[:3000])
            cache["entries"] = trimmed
        cp = scan_cache_path(codex_home)
        tmp = cp.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(cp)
    except Exception:
        pass


def get_pid_cmdline(pid: int) -> str | None:
    """检查 PID 是否存活并返回其可执行文件路径或命令行（返回 None 表示进程已明确退出）。"""
    if pid <= 0:
        return None
    try:
        if os.name == "nt":
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            ERROR_INVALID_PARAMETER = 87

            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                err = ctypes.get_last_error()
                if err == ERROR_ACCESS_DENIED:
                    return ""
                if err == ERROR_INVALID_PARAMETER:
                    return None
                # 罕见系统错误时用 tasklist 兜底，超时保守视为存活（绝不因高负载误杀/误标）
                try:
                    tl = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=4,
                    )
                    return "" if str(pid) in (tl.stdout or "") else None
                except Exception:
                    return ""
            try:
                exit_code = ctypes.c_ulong(0)
                if k32.GetExitCodeProcess(h, ctypes.byref(exit_code)):
                    if exit_code.value != STILL_ACTIVE:
                        return None
                size = ctypes.c_ulong(1024)
                buf = ctypes.create_unicode_buffer(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) and buf.value:
                    return buf.value
                return ""
            finally:
                k32.CloseHandle(h)

        # Linux / 容器优先读 /proc/<pid>/cmdline（毫秒级零子进程）
        proc_cmd = pathlib.Path(f"/proc/{pid}/cmdline")
        if proc_cmd.exists():
            raw = proc_cmd.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
            return raw
        os.kill(pid, 0)
        res = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, timeout=4)
        return (res.stdout or "").strip()
    except PermissionError:
        return ""
    except ProcessLookupError:
        return None
    except subprocess.TimeoutExpired:
        return ""
    except Exception:
        return None


_RE_NON_WORKER_CODEX_DAEMON = re.compile(
    r"(?:^|\s)(?:app-server|exec-server|mcp-server)(?:\s|$)",
    re.IGNORECASE,
)


def get_active_codex_processes() -> list[dict[str, Any]]:
    """跨平台只读检测当前存活的 codex exec/resume 进程及其命令行（排除桌面端 app-server / exec-server / mcp-server）。"""
    if os.environ.get("CODEX_GUARD_IGNORE_HOST_PROCS") == "1":
        return []
    procs: list[dict[str, Any]] = []
    try:
        if os.name == "nt":
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.Name -match '^codex(\\.exe)?$' -or ($_.CommandLine -and $_.CommandLine -match 'codex(\\.exe)?\\s+exec') } | "
                "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
            )
            res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, errors="replace", timeout=8)
            raw = (res.stdout or "").strip()
            if raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    cmd = str(item.get("CommandLine") or "")
                    if "codex_relay_guard.py" in cmd or "codex_task_runner.py" in cmd:
                        continue
                    if _RE_NON_WORKER_CODEX_DAEMON.search(cmd):
                        continue
                    procs.append({"pid": int(item.get("ProcessId") or 0), "name": str(item.get("Name") or ""), "cmdline": cmd})
        else:
            res = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=6)
            raw_matches: list[dict[str, Any]] = []
            parent_map: dict[int, int] = {}
            codex_bin_re = re.compile(
                r"(^|[/\\])codex(?:[-.](?:linux|darwin|win|x86_64|aarch64|arm64|exe|js|mjs|cjs)[A-Za-z0-9._-]*)?(\s|$)",
                re.IGNORECASE,
            )
            for line in (res.stdout or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 2)
                if len(parts) < 3:
                    continue
                pid_s, ppid_s, cmd = parts
                try:
                    pid_i, ppid_i = int(pid_s), int(ppid_s)
                except ValueError:
                    continue
                parent_map[pid_i] = ppid_i
                if "codex_relay_guard.py" in cmd or "codex_task_runner.py" in cmd:
                    continue
                if codex_bin_re.search(cmd) and not _RE_NON_WORKER_CODEX_DAEMON.search(cmd):
                    raw_matches.append({"pid": pid_i, "ppid": ppid_i, "name": "codex", "cmdline": cmd})
            # 过滤 npm/node/sh 包装层与底层 Rust codex 二进制产生的祖先-子进程重复计数
            matched_pids = {m["pid"] for m in raw_matches}
            for m in raw_matches:
                anc = m["ppid"]
                seen_anc: set[int] = set()
                has_matched_ancestor = False
                while anc > 1 and anc not in seen_anc:
                    if anc in matched_pids:
                        has_matched_ancestor = True
                        break
                    seen_anc.add(anc)
                    anc = parent_map.get(anc, 0)
                if has_matched_ancestor:
                    continue
                procs.append({"pid": m["pid"], "name": m["name"], "cmdline": m["cmdline"]})
    except Exception:
        pass
    return procs


# ---------------- 不可恢复断裂会话黑名单（防重启后死循环撞墙） ----------------

def load_unrecoverable(codex_home: str | None) -> dict[str, Any]:
    up = unrecoverable_path(codex_home)
    if not up.exists():
        return {}
    try:
        data = json.loads(up.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _infer_unrecoverable_kind(info: dict[str, Any] | None) -> str:
    if not isinstance(info, dict):
        return ""
    kind = str(info.get("kind") or "").strip().lower()
    if kind in ("retry_cap", "missing_tool_history", "capped_100", "relay_secret", "session_policy_blocked", "internal_project_blocked", "context_wall", "subagent_parent_required", "reasoning_or_context_broken", "other"):
        return kind
    reason = str(info.get("reason") or "")
    low = reason.lower()
    if "企业内部" in reason or "内网" in reason or "internal_project" in low:
        return "internal_project_blocked"
    if "安全策略屏蔽" in reason or "策略屏蔽" in reason or "session_policy_blocked" in low:
        return "session_policy_blocked"
    if "推理" in reason or "接续失败" in reason or "encrypted_content" in low or "reasoning" in low:
        return "reasoning_or_context_broken"
    if "父会话" in reason or "sub-agent" in low or "subagent" in low:
        return "subagent_parent_required"
    if "无进展" in reason or "retry" in low:
        return "retry_cap"
    if "密钥" in reason or "认证头" in reason or "违规" in reason or "secret" in low:
        return "relay_secret"
    if "100" in reason or "上限" in reason or "capped" in low or "assistant_turns_limit" in low:
        return "capped_100"
    if "上下文压缩" in reason or "context" in low:
        return "context_wall"
    if "工具" in reason or "tool" in low:
        return "missing_tool_history"
    return "other"


def save_unrecoverable(codex_home: str | None, data: dict[str, Any]) -> None:
    up = unrecoverable_path(codex_home)
    tmp = up.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(up)


def mark_unrecoverable(codex_home: str | None, thread_id: str, reason: str, kind: str = "") -> None:
    data = load_unrecoverable(codex_home)
    resolved_kind = kind or _infer_unrecoverable_kind({"reason": reason})
    data[thread_id] = {
        "kind": resolved_kind,
        "reason": reason[:300],
        "marked_at": time.time(),
        "marked_str": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_unrecoverable(codex_home, data)


# ---------------- 原子锁（带 boot_id 防云端重启 PID 复用） ----------------

def read_active_lock(codex_home: str | None, thread_id: str) -> dict[str, Any] | None:
    lp = lock_path(codex_home, thread_id)
    if not lp.exists():
        return None
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
        cur_boot = get_boot_id()
        lock_boot = str(data.get("boot_id") or "")
        # 核心防云端重启：只要 boot_id 确实变了，旧锁 100% 是重启前残留的僵尸锁，立刻清理
        if lock_boot and not is_same_boot(lock_boot, cur_boot):
            lp.unlink(missing_ok=True)
            return None
        pid = int(data.get("pid") or 0)
        cmdline = get_pid_cmdline(pid)
        if cmdline is None:
            lp.unlink(missing_ok=True)
            return None
        # 若能读到命令行，额外校验它确实是 python/codex 守护进程而非重启后复用的无关系统进程
        if cmdline and not any(k in cmdline.lower() for k in ("python", "codex", "pytest", "unittest")):
            lp.unlink(missing_ok=True)
            return None
        return data
    except Exception:
        return None


def active_resume_threads(codex_home: str | None) -> set[str]:
    """Include reservations whose Codex process has not started yet."""
    gdir = resolve_guard_dir(codex_home)
    active = set()
    for lp in gdir.glob("lock_*.json"):
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            tid = str(data.get("thread_id") or "")
            if tid and read_active_lock(codex_home, tid) is not None:
                active.add(tid.lower())
        except Exception:
            pass
    return active


def count_active_resume_locks(codex_home: str | None) -> int:
    return len(active_resume_threads(codex_home))


def active_resume_threads_all_accounts(codex_home: str | None) -> set[str]:
    """Collect active resume locks across base_home and all registered sibling accounts."""
    base = resolve_shared_base_home(codex_home)
    seen_homes: set[pathlib.Path] = {base}
    if codex_home:
        seen_homes.add(resolve_codex_home(codex_home).resolve())
    for rec in list_registered_account_homes(base):
        h = rec.get("codex_home")
        if h:
            p = pathlib.Path(str(h)).resolve()
            if p.is_dir():
                seen_homes.add(p)
    active: set[str] = set()
    for h in seen_homes:
        if (h / "relay_guard").is_dir():
            active.update(active_resume_threads(str(h)))
    return active


def concurrency_slots_dir(codex_home: str | None) -> pathlib.Path:
    d = resolve_guard_dir(str(resolve_shared_base_home(codex_home))) / "concurrency_slots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _is_fresh_lock_file(path: pathlib.Path, grace_sec: float = 3.0) -> bool:
    try:
        return (time.time() - path.stat().st_mtime) < grace_sec
    except OSError:
        return False


def _read_active_slot_file(sp: pathlib.Path) -> dict[str, Any] | None:
    if not sp.exists():
        return None
    try:
        raw = sp.read_text(encoding="utf-8")
        if not raw.strip():
            if _is_fresh_lock_file(sp):
                return {"pid": 0, "codex_pid": 0, "boot_id": get_boot_id(), "pending_write": True}
            sp.unlink(missing_ok=True)
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            if _is_fresh_lock_file(sp):
                return {"pid": 0, "codex_pid": 0, "boot_id": get_boot_id(), "pending_write": True}
            sp.unlink(missing_ok=True)
            return None
        cur_boot = get_boot_id()
        lock_boot = str(data.get("boot_id") or "")
        if lock_boot and not is_same_boot(lock_boot, cur_boot):
            sp.unlink(missing_ok=True)
            return None
        pid = int(data.get("pid") or 0)
        cpid = int(data.get("codex_pid") or 0)
        alive = False
        for probe_pid in (pid, cpid):
            if probe_pid <= 0:
                continue
            cmdline = get_pid_cmdline(probe_pid)
            if cmdline is None:
                continue
            if cmdline and not any(k in cmdline.lower() for k in ("python", "codex", "pytest", "unittest", "cmd", "sh")):
                continue
            alive = True
            break
        if not alive:
            if _is_fresh_lock_file(sp, grace_sec=1.5):
                return data
            sp.unlink(missing_ok=True)
            return None
        return data
    except (PermissionError, ValueError):
        if _is_fresh_lock_file(sp):
            return {"pid": 0, "codex_pid": 0, "boot_id": get_boot_id(), "pending_write": True}
        try:
            sp.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    except OSError:
        return None


def list_active_concurrency_slots(codex_home: str | None) -> list[dict[str, Any]]:
    """Return live OS-atomic concurrency slot leases (cleaning dead/post-reboot stale slots)."""
    sdir = resolve_shared_base_home(codex_home) / "relay_guard" / "concurrency_slots"
    if not sdir.is_dir():
        return []
    active: list[dict[str, Any]] = []
    for sp in sorted(sdir.glob("slot_*.lock")):
        rec = _read_active_slot_file(sp)
        if rec is not None:
            active.append(rec)
    return active


def acquire_concurrency_slot(
    codex_home: str | None,
    limit: int,
    *,
    kind: str,
    label: str = "",
    thread_id: str = "",
) -> tuple[pathlib.Path | None, str]:
    """
    OS-level atomic global concurrency slot gate (O_CREAT | O_EXCL across slot_0 .. slot_{limit-1}).
    Guarantees simultaneous launchers cannot overshoot `limit` even under zero-delay races.
    """
    cap = max(1, int(limit or 1))
    sdir = concurrency_slots_dir(codex_home)
    # Count any active overflow slots (index >= cap from an earlier higher cap) once
    overflow_live = 0
    for sp in sorted(sdir.glob("slot_*.lock")):
        m = re.fullmatch(r"slot_(\d+)\.lock", sp.name)
        if m and int(m.group(1)) >= cap:
            if _read_active_slot_file(sp) is not None:
                overflow_live += 1
    effective_cap = max(0, cap - overflow_live)
    if effective_cap <= 0:
        return None, f"全局硬并发槽位已满({overflow_live}/{cap})"

    cur_boot = get_boot_id()
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "codex_pid": 0,
            "boot_id": cur_boot,
            "kind": kind,
            "label": str(label or "")[:80],
            "thread_id": str(thread_id or "").lower(),
            "acquired_at": time.time(),
            "acquired_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
        ensure_ascii=False,
    )
    for idx in range(effective_cap):
        sp = sdir / f"slot_{idx}.lock"
        for _attempt in range(2):
            try:
                fd = os.open(str(sp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                if os.name != "nt":
                    try:
                        os.chmod(sp, 0o600)
                    except OSError:
                        pass
                return sp, ""
            except FileExistsError:
                if _read_active_slot_file(sp) is not None:
                    break
                # Stale lock was purged by _read_active_slot_file; retry O_EXCL once
                continue
    return None, f"全局硬并发槽位已满({cap}/{cap})"


def update_concurrency_slot_pid(slot_path: pathlib.Path | None, codex_pid: int) -> None:
    if not slot_path or not slot_path.exists():
        return
    try:
        data = json.loads(slot_path.read_text(encoding="utf-8"))
        if int(data.get("pid") or 0) != os.getpid() or str(data.get("boot_id") or "") != get_boot_id():
            return
        data["codex_pid"] = int(codex_pid)
        _atomic_write_json_safe(slot_path, data)
    except Exception:
        pass


def release_concurrency_slot(slot_path: pathlib.Path | None) -> None:
    if not slot_path:
        return
    try:
        if slot_path.exists():
            data = json.loads(slot_path.read_text(encoding="utf-8"))
            if int(data.get("pid") or 0) == os.getpid() and str(data.get("boot_id") or "") == get_boot_id():
                slot_path.unlink(missing_ok=True)
    except Exception:
        pass


def occupied_slots(
    procs: list[dict[str, Any]],
    reserved: set[str],
    slot_records: list[dict[str, Any]] | None = None,
) -> int:
    """Count every live codex process plus unmatched resume reservations and pre-spawn atomic slot leases."""
    waiting = set(reserved)
    live_pids: set[int] = set()
    live_resume_tids: set[str] = set()
    for proc in procs:
        pid_i = int(proc.get("pid") or 0)
        if pid_i > 0:
            live_pids.add(pid_i)
        # Only the ID immediately after resume identifies its child. IDs in task
        # descriptions must never reduce the slot count.
        match = re.search(r"""(?:^|\s)["']?resume["']?\s+["']?([0-9a-f-]{36})(?=["'\s]|$)""",
                          proc.get("cmdline", ""), re.I)
        if match:
            rtid = match.group(1).lower()
            live_resume_tids.add(rtid)
            waiting.discard(rtid)

    unmatched_slots = 0
    for rec in (slot_records or []):
        cpid = int(rec.get("codex_pid") or 0)
        if cpid > 0 and cpid in live_pids:
            continue
        stid = str(rec.get("thread_id") or "").lower()
        if stid and (stid in live_resume_tids or stid in waiting):
            continue
        unmatched_slots += 1
    return len(procs) + len(waiting) + unmatched_slots


def purge_stale_locks(codex_home: str | None) -> int:
    """扫描 relay_guard/ 下全部锁文件与并发槽位锁，自动清理跨重启(boot_id不同)或已死PID的僵尸锁。"""
    gdir = resolve_guard_dir(codex_home)
    removed = 0
    for lp in gdir.glob("lock_*.json"):
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            tid = str(data.get("thread_id") or "")
            if tid:
                if read_active_lock(codex_home, tid) is None and not lp.exists():
                    removed += 1
            else:
                lp.unlink(missing_ok=True)
                removed += 1
        except Exception:
            lp.unlink(missing_ok=True)
            removed += 1
    sdir = resolve_shared_base_home(codex_home) / "relay_guard" / "concurrency_slots"
    if sdir.is_dir():
        for sp in sdir.glob("slot_*.lock"):
            if _read_active_slot_file(sp) is None and not sp.exists():
                removed += 1
    return removed


def acquire_thread_lock(codex_home: str | None, thread_id: str) -> tuple[bool, str]:
    lp = lock_path(codex_home, thread_id)
    existing = read_active_lock(codex_home, thread_id)
    if existing:
        return False, f"已被存活进程 PID={existing.get('pid')} 锁定"
    payload = json.dumps(
        {
            "thread_id": thread_id,
            "pid": os.getpid(),
            "boot_id": get_boot_id(),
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
            if int(data.get("pid") or 0) == os.getpid() and str(data.get("boot_id") or "") == get_boot_id():
                lp.unlink(missing_ok=True)
    except Exception:
        pass


# ---------------- 全局 429 / 403 熔断器 ----------------

def load_breaker(codex_home: str | None, base_max_concurrency: int = 20) -> dict[str, Any]:
    bp = breaker_path(codex_home)
    default: dict[str, Any] = {
        "state": "OPEN",  # OPEN | COOLDOWN_429 | HALT_403
        "consecutive_429": 0,
        "cooldown_until": 0.0,
        "recommended_max_concurrency": base_max_concurrency,
        "throttled_by_429": False,
        "last_reason": "",
        "updated_at": 0.0,
    }
    if not bp.exists():
        return default
    raw_data: dict[str, Any] = {}
    try:
        loaded = json.loads(bp.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_data = loaded
            default.update(raw_data)
    except Exception:
        pass

    if default["state"] == "COOLDOWN_429" and time.time() >= float(default.get("cooldown_until") or 0):
        default["state"] = "OPEN"

    if "throttled_by_429" not in raw_data:
        last_reason = str(default.get("last_reason") or "")
        default["throttled_by_429"] = bool(
            default["state"] == "COOLDOWN_429"
            or int(default.get("consecutive_429") or 0) > 0
            or ("429" in last_reason and last_reason != "manual_reset")
        )

    if default["state"] == "HALT_403":
        default["recommended_max_concurrency"] = 0
    elif not default["throttled_by_429"]:
        default["recommended_max_concurrency"] = base_max_concurrency
    elif int(default.get("recommended_max_concurrency") or 0) <= 0:
        default["recommended_max_concurrency"] = max(1, base_max_concurrency // 2)
    return default


def save_breaker(codex_home: str | None, state: dict[str, Any]) -> None:
    bp = breaker_path(codex_home)
    state["updated_at"] = time.time()
    state["updated_str"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _atomic_write_json_safe(bp, state)


def trip_429(
    codex_home: str | None,
    reason: str,
    base_max_concurrency: int = 20,
    *,
    subtype: str = "",
) -> dict[str, Any]:
    st = load_breaker(codex_home, base_max_concurrency)
    if st["state"] == "HALT_403":
        return st
    c = int(st.get("consecutive_429") or 0) + 1
    resolved_subtype = subtype or "rate_limit_429"
    tp_hits = int(st.get("temp_protection_hits") or 0)
    if resolved_subtype == "rate_limit_429_temp_protection":
        tp_hits += 1
        if tp_hits >= 2:
            # 连续触发「临时请求保护」极可能已是风控定性限制（不会自动解除），立刻硬停机等待人工核实，绝不反复试探撞墙！
            return trip_403(
                codex_home,
                f"连续 {tp_hits} 次触发「临时请求保护」(疑似风控定性限制，不会自动解除)，已硬停机待人工核实后再 --reset：{reason}",
            )
        backoff = min(600, 180 * (2 ** (c - 1))) + random.randint(10, 25)
    elif resolved_subtype == "rate_limit_429_concurrency":
        # Concurrency spikes recover much faster once dropped to 1-slot probe
        backoff = min(180, 30 * (2 ** (c - 1))) + random.randint(3, 8)
    else:
        backoff = min(600, 60 * (2 ** (c - 1))) + random.randint(5, 15)
    cur_cap = int(st.get("recommended_max_concurrency") or base_max_concurrency)
    new_cap = 1 if resolved_subtype == "rate_limit_429_temp_protection" else max(1, cur_cap // 2)
    ceiling = max(base_max_concurrency, int(st.get("throttle_ceiling") or base_max_concurrency))
    st.update(
        {
            "state": "COOLDOWN_429",
            "consecutive_429": c,
            "temp_protection_hits": tp_hits,
            "cooldown_until": time.time() + backoff,
            "cooldown_until_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + backoff)),
            "throttled_by_429": True,
            "throttle_ceiling": ceiling,
            "recommended_max_concurrency": new_cap,
            "last_429_subtype": resolved_subtype,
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
            "throttled_by_429": False,
            "recommended_max_concurrency": 0,
            "last_reason": reason[:300],
        }
    )
    save_breaker(codex_home, st)
    return st


def record_success(codex_home: str | None, base_max_concurrency: int = 20) -> dict[str, Any]:
    st = load_breaker(codex_home, base_max_concurrency)
    if st["state"] in ("HALT_403", "COOLDOWN_429"):
        return st
    if not st.get("throttled_by_429"):
        # 未触发 429 降速时，load_breaker 仍以 throttled_by_429=False 为准返回调用方并发上限；
        # 磁盘上同步写入正数 base_max_concurrency（而非 0），避免外部脚本直读 circuit_breaker.json 误判推荐并发=0。
        st.update(
            {
                "state": "OPEN",
                "consecutive_429": 0,
                "temp_protection_hits": 0,
                "cooldown_until": 0.0,
                "throttled_by_429": False,
                "recommended_max_concurrency": base_max_concurrency,
            }
        )
        st.pop("throttle_ceiling", None)
        save_breaker(codex_home, st)
        st["recommended_max_concurrency"] = base_max_concurrency
        return st

    cur_cap = max(1, int(st.get("recommended_max_concurrency") or 1))
    ceiling = max(base_max_concurrency, int(st.get("throttle_ceiling") or base_max_concurrency))
    # 成功回调只允许稳步回升，绝不因早期 2 并发 worker 晚结束而把当前并发上限反向拖低
    new_cap = min(ceiling, cur_cap + 1)
    recovered_full = new_cap >= ceiling
    st.update(
        {
            "state": "OPEN",
            "consecutive_429": 0,
            "temp_protection_hits": 0,
            "cooldown_until": 0.0,
            "throttled_by_429": not recovered_full,
            "recommended_max_concurrency": ceiling if recovered_full else new_cap,
        }
    )
    if recovered_full:
        st.pop("throttle_ceiling", None)
    save_breaker(codex_home, st)
    st["recommended_max_concurrency"] = base_max_concurrency if recovered_full else new_cap
    return st


def reset_breaker(codex_home: str | None, base_max_concurrency: int = 20) -> dict[str, Any]:
    st = {
        "state": "OPEN",
        "consecutive_429": 0,
        "temp_protection_hits": 0,
        "cooldown_until": 0.0,
        "throttled_by_429": False,
        "recommended_max_concurrency": base_max_concurrency,
        "last_reason": "manual_reset",
    }
    save_breaker(codex_home, st)
    st["recommended_max_concurrency"] = base_max_concurrency
    return st


# ---------------- 会话解析与高并发进行中判定 ----------------

def count_unnamed_exec_procs(active_procs: list[dict[str, Any]]) -> int:
    uuid_pat = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
    return sum(1 for pr in active_procs if "exec" in pr.get("cmdline", "").lower() and not uuid_pat.search(pr.get("cmdline", "")))


def _parse_iso_timestamp(ts: Any) -> float:
    if not isinstance(ts, str) or not ts:
        return 0.0
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return float(datetime.datetime.fromisoformat(s).timestamp())
    except Exception:
        return 0.0


def _cmdline_matches_cwd(cmdline: str, cwd: str) -> bool:
    if not cmdline or not cwd:
        return False
    low = cmdline.lower() if os.name == "nt" else cmdline
    candidates = [cwd]
    try:
        rp = os.path.realpath(cwd)
        if rp and rp not in candidates:
            candidates.append(rp)
    except OSError:
        pass
    for c in candidates:
        c_norm = c.rstrip("\\/")
        if not c_norm or len(c_norm) < 4:
            continue
        needle = c_norm.lower() if os.name == "nt" else c_norm
        if needle in low:
            return True
        if os.name == "nt" and needle.replace("\\", "/") in low.replace("\\", "/"):
            return True
    return False


def is_session_running(
    codex_home: str | None,
    thread_id: str,
    mtime: float,
    unclosed: bool,
    active_procs: list[dict[str, Any]],
    unnamed_exec_count: int,
    active_grace_sec: int = 300,
    after_reboot: bool = False,
    cwd: str = "",
) -> tuple[bool, str]:
    now = time.time()
    age_sec = max(0.0, now - mtime)
    uuid_pat = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)

    if thread_id:
        lk = read_active_lock(codex_home, thread_id)
        if lk:
            return True, f"原子锁有效(PID={lk.get('pid')}, boot={lk.get('boot_id', '')[:12]})"
        tid_low = thread_id.lower()
        for pr in active_procs:
            if tid_low in pr.get("cmdline", "").lower():
                return True, f"存活进程 PID={pr['pid']} 命令行匹配此 thread_id"

    if unclosed:
        if cwd and active_procs:
            tid_low = thread_id.lower() if thread_id else ""
            for pr in active_procs:
                cmd = pr.get("cmdline", "")
                if "exec" not in cmd.lower():
                    continue
                m_uuid = uuid_pat.search(cmd)
                if m_uuid and tid_low and m_uuid.group(0).lower() != tid_low:
                    continue
                if _cmdline_matches_cwd(cmd, cwd):
                    return True, f"存活进程 PID={pr['pid']} 工作目录匹配此未闭合会话(防 Windows NTFS mtime 延迟误判)"
        if unnamed_exec_count > 0 and age_sec <= active_grace_sec:
            return True, f"存在 {unnamed_exec_count} 个未名新建 codex exec 进程且文件 {int(age_sec)}s 前更新(<= {active_grace_sec}s)"
        # 在明确刚经历云端重启(recover 模式)且本机无活跃 codex 进程时，不因 90s 热写入误判为 RUNNING
        if not after_reboot and age_sec <= 90:
            return True, f"文件仅在 {int(age_sec)}s 前刚写入且回合未闭合(90s 热写入保护)"

    return False, ""


def classify_tail_error(message: str) -> str:
    """Only return fixed labels. Error strings may include private request data."""
    if not message:
        return ""
    if RE_MISSING_ENV.search(message):
        return "missing_env"
    if RE_CAPPED_100.search(message):
        return "capped_100"
    if RE_INTERNAL_PROJECT_BLOCKED.search(message):
        return "internal_project"
    if RE_403_SESSION_BLOCKED.search(message):
        return "session_blocked"
    if RE_RELAY_SECRET_ERROR.search(message):
        return "relay_secret"
    if RE_403_401.search(message):
        return "auth"
    if RE_429.search(message):
        return "rate_limit"
    if re.search(r"cancelled|canceled|user_abort|用户取消|手动停止", message, re.I):
        return "cancelled"
    if re.search(r"timed?[_ ]?out|超时", message, re.I):
        return "timeout"
    if re.search(
        r"disconnect|stream[_ ]?(?:closed|error|ended|interrupted)|connection (?:reset|closed|aborted)|unexpected eof|\beof\b|broken pipe|http\s*50[0234]|\b50[234]\b|bad gateway|service unavailable|gateway timeout|upstream|server[_ ]error|\binterrupted\b|断流|连接中断",
        message,
        re.I,
    ):
        return "stream"
    return "other"


def classify_429_subtype(text: str) -> str:
    """Return a fixed, secret-free 429 subtype (temp_protection vs concurrency vs daily quota vs rpm vs generic)."""
    if not text:
        return "rate_limit_429"
    if re.search(
        r"(?:临时请求保护|本次请求暂时受限|避免连续取消或重复发送|temporary[_ -]?request[_ -]?protection)",
        text,
        re.IGNORECASE,
    ):
        return "rate_limit_429_temp_protection"
    if re.search(
        r"(?:concurrency|concurrent|in[-_ ]?flight|active[_ -]?session|并发上限|并发超限|并发已满|并发限制|并发排队|同时运行)",
        text,
        re.IGNORECASE,
    ):
        return "rate_limit_429_concurrency"
    if re.search(
        r"(?:daily[_ -]?limit|quota[_ -]?exceeded|insufficient[_ ]?quota|每日额度|当日上限|额度用尽|额度已用尽|今日额度|已达当日)",
        text,
        re.IGNORECASE,
    ):
        return "rate_limit_429_daily_quota"
    if re.search(r"(?:\brpm\b|\btpm\b|per[_ -]?minute|请求过于频繁)", text, re.IGNORECASE):
        return "rate_limit_429_rpm"
    return "rate_limit_429"


def prepare_child_tmp_env(
    env: dict[str, str],
    codex_home: str | None,
    cwd: str | None = None,
    *,
    _small_tmp_bytes: int | None = None,
) -> pathlib.Path | None:
    """On Linux/POSIX containers with a small tmpfs /tmp (e.g. 512MB), redirect child TMPDIR & caches to large disk.

    Prevents pip/uv/npm installs from filling 512MB /tmp tmpfs (causing 20m ENOSPC hangs or RAM-backed OOM reboots).
    Returns the per-worker temporary directory path for cleanup in finally:.
    """
    if _small_tmp_bytes is None and os.name == "nt":
        return None
    try:
        if _small_tmp_bytes is not None:
            tmp_total = _small_tmp_bytes
            tmp_free = _small_tmp_bytes
        else:
            usage_tmp = shutil.disk_usage("/tmp")
            tmp_total = usage_tmp.total
            tmp_free = usage_tmp.free
        # Only redirect when /tmp total < 2 GiB or free < 512 MiB
        if tmp_total >= 2 * 1024**3 and tmp_free >= 512 * 1024**2:
            return None

        candidates: list[pathlib.Path] = []
        if cwd:
            try:
                p_cwd = pathlib.Path(cwd).expanduser().resolve()
                candidates.append(p_cwd.parent if p_cwd.parent != p_cwd else p_cwd)
            except OSError:
                pass
        try:
            candidates.append(resolve_codex_home(codex_home))
        except Exception:
            pass

        chosen: pathlib.Path | None = None
        for cand in candidates:
            probe = cand if cand.exists() else cand.parent
            if not probe.exists():
                continue
            try:
                u = shutil.disk_usage(probe)
                if u.free > max(tmp_free * 2, 1024**3) or _small_tmp_bytes is not None:
                    chosen = cand
                    break
            except OSError:
                continue
        if chosen is None:
            return None

        base_tmp = chosen / ".codex_runner_tmp"
        worker_tmp = base_tmp / f"w_{os.getpid()}_{int(time.time() * 1000)}"
        worker_tmp.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(worker_tmp)
        env["TEMP"] = str(worker_tmp)
        env["TMP"] = str(worker_tmp)
        env.setdefault("PIP_NO_CACHE_DIR", "1")
        env.setdefault("UV_CACHE_DIR", str(base_tmp / "uv_cache"))
        env.setdefault("NPM_CONFIG_CACHE", str(base_tmp / "npm_cache"))
        return worker_tmp
    except Exception:
        return None


def cleanup_child_tmp_dir(tmp_dir: pathlib.Path | None) -> None:
    if tmp_dir is None:
        return
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass


def extract_cli_error_text(stdout: str | None, stderr: str | None) -> str:
    """Focus CLI failure classification on Codex's actual error output instead of buried repo tool logs.

    Long Codex turns stream tens of KB of repo test/grep output (which may legitimately contain strings
    such as 'Invalid API key' or '401 Unauthorized'). Focusing on explicit Codex error lines plus the
    tail of stderr/stdout prevents unrelated repo logs from tripping global HALT_403 / COOLDOWN_429.
    """
    out = stdout or ""
    err = stderr or ""
    # Strip benign JSONL tool/message output lines from codex exec --json stdout so repo files or AGENTS.md
    # mentioning "codex-auto-review" / "403" never pollute CLI failure classification.
    filtered_out_lines: list[str] = []
    for ln in out.splitlines():
        s = ln.strip()
        if s.startswith("{") and '"type"' in s:
            try:
                ev = json.loads(s)
                if isinstance(ev, dict):
                    ev_t = str(ev.get("type") or "")
                    if ev_t in ("thread.started", "turn.started", "turn.completed", "item.started", "item.updated", "item.completed"):
                        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                        if str(item.get("type") or "") != "error":
                            continue
            except ValueError:
                pass
        filtered_out_lines.append(ln)
    clean_out = "\n".join(filtered_out_lines)
    if len(clean_out) + len(err) <= 4000:
        return f"{clean_out}\n{err}".strip()
    parts: list[str] = []
    err_line_re = re.compile(
        r"(?:^(?:ERROR|Error|fatal):|unexpected status \d{3}|请求已拦截|该会话已被安全策略屏蔽"
        r"|检测到企业内部项目|检测到专有版权声明|Proprietary copyright notice detected|本会话无法采用，已停止以节省配额"
        r"|assistant_turns_limit|临时请求保护|本次请求暂时受限|80\s*(?:助手)?轮上限|95\s*次调用"
        r"|(?:403|forbidden|unsupported|不支持|拒绝)[^\n]{0,80}codex[-_ ]?auto[-_ ]?review"
        r"|Missing environment variable:|\"code\"\s*:\s*\"invalid_request_error\")",
        re.IGNORECASE,
    )
    for src in (err, clean_out):
        matched = [ln for ln in src.splitlines() if err_line_re.search(ln)]
        if matched:
            parts.extend(matched[-10:])
    tail_err = err[-2500:].strip()
    if tail_err:
        parts.append(tail_err)
    elif clean_out:
        parts.append(clean_out[-2500:].strip())
    return "\n".join(parts).strip()


def _classify_cli_failure(text: str) -> str:
    """Return a fixed, secret-free error label for non-zero Codex CLI exits."""
    if not text:
        return "unknown"
    if RE_CAPPED_100.search(text):
        return "capped_100"
    if RE_INTERNAL_PROJECT_BLOCKED.search(text):
        return "internal_project_blocked"
    if RE_403_SESSION_BLOCKED.search(text):
        return "session_policy_blocked"
    if RE_RELAY_SECRET_ERROR.search(text):
        return "relay_secret"
    if RE_403_401.search(text):
        if RE_403_AUTO_REVIEW.search(text):
            return "auth_403_auto_review"
        return "auth_403_401"
    if RE_429.search(text):
        return classify_429_subtype(text)
    if RE_MISSING_ENV.search(text):
        return "missing_env"
    if RE_SUBAGENT_PARENT_REQUIRED.search(text):
        return "subagent_parent_required"
    if RE_REASONING_OR_CONTEXT_BROKEN.search(text):
        return "reasoning_or_context_broken"
    if RE_UNRECOVERABLE_HISTORY.search(text):
        return "unrecoverable_history"
    if re.search(r"no session found|thread not found|rollout not found|session.*not found", text, re.I):
        return "session_not_found"
    if re.search(r"unknown field|invalid config|failed to parse config|config\.toml", text, re.I):
        return "config_error"
    if re.search(r"no such file or directory|cannot find the path|failed to change directory", text, re.I):
        return "cwd_missing"
    if classify_tail_error(text) in ("stream", "timeout"):
        return "stream_or_timeout"
    return "unknown"


def _parse_rollout_static(path: pathlib.Path, scan_cache: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, bool]:
    """解析 rollout-*.jsonl 的静态内容并按 (size, mtime_ns) 走增量缓存，避免 900+ 文件每次重复全量扫描。"""
    try:
        st = path.stat()
    except OSError as exc:
        return {"error": str(exc)}, False

    key = str(path)
    entries = scan_cache.get("entries") if isinstance(scan_cache, dict) else None
    if isinstance(entries, dict):
        cached = entries.get(key)
        if (
            isinstance(cached, dict)
            and cached.get("size") == st.st_size
            and cached.get("mtime_ns") == st.st_mtime_ns
            and not (os.name == "nt" and cached.get("in_open_turn"))
        ):
            return cached, False

    thread_id = ""
    cwd = ""
    is_subagent = False
    models_seen: list[str] = []
    turn_context_count = 0
    user_msg_event_count = 0
    top_token_usage_count = 0
    event_token_count_unique = 0
    last_total_tokens: int | None = None
    last_input_tokens = 0
    fallback_tool_rounds = 0
    in_tool_burst = False
    last_was_assistant_text = False
    last_meaningful_kind = ""  # assistant_message | reasoning | tool_call | tool_output | user_message | aborted
    turn_aborted_at_end = False
    in_open_turn = False
    last_task_complete_has_msg = False
    last_task_complete_clean = False
    tail_error = ""
    terminal_event = ""
    turn_has_output = False
    relay_secret_rejected = False
    session_policy_blocked = False
    internal_project_blocked = False
    capped_100 = False
    context_wall_hit = False
    rounds_in_current_turn = 0
    turn_server_progressed = False
    failed_empty_turns = 0
    task_started = 0
    task_complete = 0
    call_ids: set[str] = set()
    current_calls: set[str] = set()
    output_ids: set[str] = set()
    last_event_type = ""
    last_event_ts_str = ""
    secret_hit_lines = 0

    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if not line or line == "\n":
                    continue
                if (
                    '"response_item"' not in line
                    and '"event_msg"' not in line
                    and '"session_meta"' not in line
                    and '"turn_context"' not in line
                    and '"token_usage_record"' not in line
                ):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue

                t = obj.get("type", "")
                p = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                pt = p.get("type", "")
                last_event_type = f"{t}:{pt}" if pt else t
                ts_val = obj.get("timestamp")
                if isinstance(ts_val, str) and ts_val:
                    last_event_ts_str = ts_val

                if t in ("response_item", "event_msg") and detect_secret_hits(line) > 0:
                    secret_hit_lines += 1

                if t == "session_meta":
                    thread_id = p.get("id", thread_id)
                    cwd = p.get("cwd", cwd)
                    m_meta = str(p.get("model") or "").strip()
                    if m_meta and m_meta not in models_seen:
                        models_seen.append(m_meta)
                    src = p.get("source")
                    if src is not None:
                        if isinstance(src, str):
                            is_subagent = "subagent" in src.lower()
                        elif isinstance(src, dict):
                            is_subagent = any("subagent" in str(k).lower() for k in src.keys())
                        else:
                            is_subagent = False
                elif t == "turn_context":
                    turn_context_count += 1
                    in_tool_burst = False
                    m_tc = str(p.get("model") or "").strip()
                    if not m_tc and isinstance(p.get("collaboration_mode"), dict):
                        cm_settings = p["collaboration_mode"].get("settings")
                        if isinstance(cm_settings, dict):
                            m_tc = str(cm_settings.get("model") or "").strip()
                    if m_tc and m_tc not in models_seen:
                        models_seen.append(m_tc)
                elif t == "token_usage_record":
                    top_token_usage_count += 1
                    rounds_in_current_turn += 1
                    if task_started > 0 and not turn_server_progressed:
                        # 服务端已实际接受并响应本回合请求，说明此前旧回合遗留的未闭合 call_id 已被 CLI 清理/忽略
                        turn_server_progressed = True
                        call_ids.intersection_update(current_calls)
                        output_ids.intersection_update(current_calls)
                    usage_obj = p.get("usage") if isinstance(p.get("usage"), dict) else {}
                    inp = usage_obj.get("input_tokens")
                    if isinstance(inp, int) and inp > 0:
                        last_input_tokens = inp
                elif t == "event_msg":
                    if pt == "task_started":
                        task_started += 1
                        current_calls.clear()
                        in_open_turn = True
                        in_tool_burst = False
                        turn_aborted_at_end = False
                        last_task_complete_has_msg = False
                        last_task_complete_clean = False
                        tail_error = ""
                        terminal_event = ""
                        turn_has_output = False
                        last_meaningful_kind = ""
                        rounds_in_current_turn = 0
                        turn_server_progressed = False
                    elif pt == "task_complete":
                        task_complete += 1
                        terminal_event = "task_complete"
                        in_open_turn = False
                        if p.get("last_agent_message"):
                            turn_has_output = True
                        in_tool_burst = False
                        err_val = p.get("error")
                        err_str = ""
                        if isinstance(err_val, dict):
                            msg = str(err_val.get("message") or "").strip()
                            cei = err_val.get("codex_error_info")
                            cei_str = ""
                            if isinstance(cei, dict):
                                cei_str = " ".join(f"{k}:{v}" for k, v in cei.items() if v)
                            elif cei:
                                cei_str = str(cei).strip()
                            err_str = " | ".join(x for x in (msg, cei_str) if x).strip()
                            if not err_str and any(bool(v) for v in err_val.values()):
                                err_str = str(err_val)
                        elif err_val:
                            err_str = str(err_val).strip()
                        if err_str:
                            tail_error = classify_tail_error(err_str)
                            last_task_complete_has_msg = False
                            last_task_complete_clean = False
                            if RE_CAPPED_100.search(err_str):
                                capped_100 = True
                            elif RE_INTERNAL_PROJECT_BLOCKED.search(err_str):
                                internal_project_blocked = True
                            elif RE_RELAY_SECRET_ERROR.search(err_str):
                                relay_secret_rejected = True
                            elif RE_403_SESSION_BLOCKED.search(err_str):
                                session_policy_blocked = True
                            elif RE_UNRECOVERABLE_HISTORY.search(err_str):
                                context_wall_hit = True
                            if rounds_in_current_turn == 0 and not turn_has_output:
                                failed_empty_turns += 1
                            turn_aborted_at_end = True
                            last_meaningful_kind = "aborted"
                        else:
                            last_task_complete_clean = True
                            tail_error = ""
                            turn_aborted_at_end = False
                            # A later clean turn can supersede abandoned history, but not a
                            # missing output in the very turn that just closed.
                            call_ids.intersection_update(current_calls)
                            output_ids.intersection_update(current_calls)
                            if p.get("last_agent_message"):
                                last_meaningful_kind = "assistant_message"
                                last_was_assistant_text = True
                                last_task_complete_has_msg = True
                    elif pt == "agent_message":
                        turn_has_output = True
                        last_meaningful_kind = "assistant_message"
                        last_was_assistant_text = True
                        turn_aborted_at_end = False
                    elif pt == "item_completed":
                        item = p.get("item") if isinstance(p.get("item"), dict) else {}
                        it = str(item.get("type") or "").lower()
                        if it in ("agent_message", "assistant_message") or (it == "message" and item.get("role") == "assistant"):
                            turn_has_output = True
                            last_meaningful_kind = "assistant_message"
                            last_was_assistant_text = True
                            turn_aborted_at_end = False
                    elif pt in ("turn_aborted", "error", "stream_error", "task_failed"):
                        if pt in ("turn_aborted", "task_failed"):
                            in_open_turn = False
                        turn_aborted_at_end = True
                        last_meaningful_kind = "aborted"
                        err_hint = str(p.get("message") or p.get("error") or p.get("reason") or "")
                        terminal_event = pt
                        tail_error = classify_tail_error(err_hint) or ("stream" if pt == "stream_error" else "other")
                        if RE_CAPPED_100.search(err_hint):
                            capped_100 = True
                        elif RE_INTERNAL_PROJECT_BLOCKED.search(err_hint):
                            internal_project_blocked = True
                        elif RE_RELAY_SECRET_ERROR.search(err_hint):
                            relay_secret_rejected = True
                        elif RE_403_SESSION_BLOCKED.search(err_hint):
                            session_policy_blocked = True
                        elif RE_UNRECOVERABLE_HISTORY.search(err_hint):
                            context_wall_hit = True
                    elif pt == "user_message":
                        user_msg_event_count += 1
                        last_meaningful_kind = "user_message"
                        turn_aborted_at_end = False
                    elif pt == "token_count":
                        info = p.get("info")
                        if isinstance(info, dict):
                            last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
                            inp = last_u.get("input_tokens")
                            if isinstance(inp, int) and inp > 0:
                                last_input_tokens = inp
                            total_usage = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                            tt = total_usage.get("total_tokens")
                            if isinstance(tt, int) and tt > 0 and tt != last_total_tokens:
                                event_token_count_unique += 1
                                last_total_tokens = tt
                                rounds_in_current_turn += 1
                                if task_started > 0 and not turn_server_progressed:
                                    turn_server_progressed = True
                                    call_ids.intersection_update(current_calls)
                                    output_ids.intersection_update(current_calls)
                elif t == "response_item":
                    if pt in ("function_call", "custom_tool_call", "function_call_output",
                              "custom_tool_call_output", "reasoning") or (pt == "message" and p.get("role") == "assistant"):
                        turn_has_output = True
                    cid = p.get("call_id")
                    if pt in ("function_call", "custom_tool_call") and cid:
                        call_ids.add(str(cid))
                        current_calls.add(str(cid))
                        if not in_tool_burst:
                            fallback_tool_rounds += 1
                            in_tool_burst = True
                        last_was_assistant_text = False
                        last_meaningful_kind = "tool_call"
                        turn_aborted_at_end = False
                    elif pt in ("function_call_output", "custom_tool_call_output") and cid:
                        output_ids.add(str(cid))
                        in_tool_burst = False
                        last_meaningful_kind = "tool_output"
                    elif pt == "reasoning":
                        last_meaningful_kind = "reasoning"
                    elif pt == "message":
                        if p.get("role") == "assistant":
                            last_was_assistant_text = True
                            last_meaningful_kind = "assistant_message"
                            turn_aborted_at_end = False
                        elif p.get("role") == "user":
                            in_tool_burst = False
                            last_meaningful_kind = "user_message"
                            turn_aborted_at_end = False
    except OSError as exc:
        return {"error": str(exc)}, False

    if not thread_id:
        m = re.search(
            r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            path.name,
            re.IGNORECASE,
        )
        if m:
            thread_id = m.group(1)

    raw_user_turns = turn_context_count or user_msg_event_count or task_started
    # 扣除末尾 0 轮空失败 turn（如缺 env_key / 429 未发出），避免把空失败误算作有效用户轮
    user_turns = max(0, raw_user_turns - failed_empty_turns) if failed_empty_turns > 0 else raw_user_turns
    if top_token_usage_count > 0:
        api_rounds = top_token_usage_count
        round_source = "token_usage_record"
    elif event_token_count_unique > 0:
        api_rounds = event_token_count_unique
        round_source = "event_msg:token_count"
    else:
        api_rounds = fallback_tool_rounds + (1 if last_was_assistant_text else 0)
        round_source = "response_item_fallback"

    # 兼容旧版的本地估计。用量事件、工具批次以及服务端助手轮数并不等价。
    if fallback_tool_rounds > 0:
        assistant_rounds = min(api_rounds, fallback_tool_rounds)
        if assistant_rounds < api_rounds:
            round_source = f"{round_source}+tool_bursts"
    else:
        assistant_rounds = api_rounds

    if not turn_aborted_at_end:
        tail_error = ""
    empty_failure = bool(
        turn_aborted_at_end and terminal_event == "task_complete"
        and task_started and not turn_has_output and rounds_in_current_turn == 0
    )
    transient_empty_fail = empty_failure and tail_error == "rate_limit"
    ended_on_429 = tail_error == "rate_limit"

    # 精准判定末尾断流：
    # 空限流、调用上限、压缩墙和凭据拒收另行归类。
    if transient_empty_fail or capped_100 or context_wall_hit or relay_secret_rejected or session_policy_blocked or internal_project_blocked:
        incomplete_tail = False
    else:
        incomplete_tail = bool(
            turn_aborted_at_end
            or (
                not last_task_complete_has_msg
                and not last_task_complete_clean
                and last_meaningful_kind in ("reasoning", "tool_call", "tool_output", "user_message", "aborted")
            )
            or (
                last_task_complete_clean
                and not last_task_complete_has_msg
                and last_meaningful_kind in ("reasoning", "tool_call")
            )
        )

    last_event_ts = _parse_iso_timestamp(last_event_ts_str)
    if last_event_ts > time.time() + 60.0:
        last_event_ts = 0.0

    static_rec = {
        "size": st.st_size,
        "mtime": st.st_mtime,
        "mtime_ns": st.st_mtime_ns,
        "last_event_ts": last_event_ts,
        "thread_id": thread_id,
        "cwd": cwd,
        "is_subagent": is_subagent,
        "session_model": models_seen[0] if models_seen else "",
        "model_switched": len(models_seen) > 1,
        "user_turns": user_turns,
        "assistant_rounds": assistant_rounds,
        "api_rounds": api_rounds,
        "tool_burst_rounds": fallback_tool_rounds,
        "last_input_tokens": last_input_tokens,
        "round_source": round_source,
        "task_started": task_started,
        "task_complete": task_complete,
        "in_open_turn": in_open_turn,
        "missing_tool_count": len(call_ids - output_ids),
        "secret_hit_lines": secret_hit_lines,
        "relay_secret_rejected": relay_secret_rejected,
        "session_policy_blocked": session_policy_blocked,
        "internal_project_blocked": internal_project_blocked,
        "capped_100": capped_100,
        "context_wall_hit": context_wall_hit,
        "ended_on_429": ended_on_429,
        "tail_error": tail_error,
        "terminal_event": terminal_event,
        "empty_failure": empty_failure,
        "failed_empty_turns": failed_empty_turns,
        "turn_has_output": turn_has_output,
        "last_turn_usage_events": rounds_in_current_turn,
        "last_event": last_event_type,
        "last_meaningful_kind": last_meaningful_kind,
        "incomplete_tail": incomplete_tail,
    }
    if isinstance(entries, dict):
        entries[key] = static_rec
    return static_rec, True


def inspect_rollout(
    path: pathlib.Path,
    codex_home: str | None = None,
    min_user_turns: int = 1,
    min_assistant_rounds: int = 15,
    max_assistant_rounds: int = 100,
    active_procs: list[dict[str, Any]] | None = None,
    unnamed_exec_count: int | None = None,
    unrecoverable_map: dict[str, Any] | None = None,
    active_grace_sec: int = 300,
    after_reboot: bool = False,
    skip_subagent: bool = False,
    scan_cache: dict[str, Any] | None = None,
    cache_dirty_out: list[bool] | None = None,
    handoff_rounds: int = DEFAULT_HANDOFF_ROUNDS,
    handoff_tokens: int = DEFAULT_HANDOFF_TOKENS,
    enforce_min_rounds: bool = False,
    enforce_window_min: float = 0.0,
) -> dict[str, Any]:
    if active_procs is None:
        active_procs = get_active_codex_processes()
    if unnamed_exec_count is None:
        unnamed_exec_count = count_unnamed_exec_procs(active_procs)
    if unrecoverable_map is None:
        unrecoverable_map = load_unrecoverable(codex_home)

    static_rec, dirty = _parse_rollout_static(path, scan_cache=scan_cache)
    if dirty and cache_dirty_out is not None:
        cache_dirty_out[0] = True
    if not static_rec or "error" in static_rec:
        return {
            "file": str(path),
            "error": static_rec.get("error", "read error") if static_rec else "read error",
            "status": "READ_ERROR",
            "qualified": False,
            "resumable": False,
            "running": False,
        }

    thread_id = static_rec["thread_id"]
    cwd = static_rec["cwd"]
    is_subagent = bool(static_rec.get("is_subagent", False))
    file_size = int(static_rec.get("size") or 0)
    user_turns = int(static_rec["user_turns"])
    assistant_rounds = int(static_rec["assistant_rounds"])
    api_rounds = int(static_rec.get("api_rounds", assistant_rounds))
    tool_burst_rounds = int(static_rec.get("tool_burst_rounds", 0))
    last_input_tokens = int(static_rec.get("last_input_tokens") or 0)
    handoff_reasons: list[str] = []
    if handoff_rounds > 0 and (api_rounds >= handoff_rounds or assistant_rounds >= handoff_rounds):
        handoff_reasons.append(f"api_rounds>={handoff_rounds}")
    if handoff_tokens > 0 and last_input_tokens >= handoff_tokens:
        handoff_reasons.append(f"input_tokens>={handoff_tokens}")
    handoff_recommended = bool(handoff_reasons)
    handoff_reason = "+".join(handoff_reasons)
    round_source = static_rec["round_source"]
    task_started = int(static_rec["task_started"])
    task_complete = int(static_rec["task_complete"])
    in_open_turn = bool(static_rec.get("in_open_turn", (task_started > task_complete) or (task_started > 0 and task_complete == 0)))
    missing_tool_count = int(static_rec["missing_tool_count"])
    secret_hit_lines = int(static_rec["secret_hit_lines"])
    relay_secret_rejected = bool(static_rec.get("relay_secret_rejected", False))
    session_policy_blocked = bool(static_rec.get("session_policy_blocked", False))
    internal_project_blocked = bool(static_rec.get("internal_project_blocked", False))
    capped_100 = bool(static_rec.get("capped_100", False))
    context_wall_hit = bool(static_rec.get("context_wall_hit", False))
    ended_on_429 = bool(static_rec.get("ended_on_429", False))
    tail_error = static_rec["tail_error"]
    terminal_event = static_rec["terminal_event"]
    last_event_type = static_rec["last_event"]
    last_meaningful_kind = str(static_rec.get("last_meaningful_kind") or "")
    incomplete_tail = bool(static_rec.get("incomplete_tail", False))
    mtime = max(float(static_rec["mtime"]), float(static_rec.get("last_event_ts") or 0.0))

    # 只看最后一个回合是否仍处于打开未闭合状态，不被早期 turn_aborted 的 started>complete 历史差值误伤
    unclosed = in_open_turn
    # 已达下限且仅末轮限流时沿用本地防重复策略，不推断站方是否豁免。
    _ = (enforce_min_rounds, enforce_window_min)
    requested_min_rounds = min_assistant_rounds
    requested_min_user_turns = max(1, int(min_user_turns))
    min_assistant_rounds = effective_min_rounds(requested_min_rounds)
    min_user_turns = requested_min_user_turns
    exempt_429_qualified = bool(
        ended_on_429
        and not unclosed
        and missing_tool_count == 0
        and user_turns >= min_user_turns
        and min_assistant_rounds <= assistant_rounds <= max_assistant_rounds
    )
    if exempt_429_qualified:
        incomplete_tail = False
    mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))

    running, running_reason = is_session_running(
        codex_home=codex_home,
        thread_id=thread_id,
        mtime=mtime,
        unclosed=unclosed,
        active_procs=active_procs,
        unnamed_exec_count=unnamed_exec_count,
        active_grace_sec=active_grace_sec,
        after_reboot=after_reboot,
        cwd=cwd,
    )
    # 末轮状态独立于轮数门槛，token_count 等记账事件不能证明回复是否完整。
    tail_kind = ""
    if missing_tool_count:
        tail_kind = "missing_tool_output"
    elif static_rec["empty_failure"] and not ended_on_429:
        tail_kind = "empty_failed_attempt"
    elif tail_error and incomplete_tail:
        tail_kind = "completion_error" if terminal_event == "task_complete" else "error_event"
    elif unclosed:
        tail_kind = "open_after_message" if last_meaningful_kind == "assistant_message" else "open_turn"
    elif incomplete_tail:
        tail_kind = "incomplete_reply"
    # 未达 15 轮下限（本地与 API 估算均 < 15）且无缺工具时，站方不可能已判合格，
    # open_after_message 属于明确可恢复的中途断流，自动归入 INTERRUPTED_RESUMABLE 优先回补；
    # 已达 15 轮以上的 open_after_message 仍保持 REVIEW_REQUIRED，防误重跑已合格会话。
    under_floor_open_msg = (
        tail_kind == "open_after_message"
        and assistant_rounds < min_assistant_rounds
        and (api_rounds == 0 or api_rounds < min_assistant_rounds)
    )
    needs_review = (
        tail_kind == "empty_failed_attempt"
        or (tail_kind == "open_after_message" and not under_floor_open_msg)
        or (tail_kind in ("completion_error", "error_event")
            and (tail_error in ("auth", "missing_env", "cancelled", "other")
                 or (terminal_event == "turn_aborted" and tail_error not in ("stream", "timeout", "rate_limit"))))
    )
    interrupted = (unclosed or incomplete_tail) and not running and not needs_review
    unrec_info = unrecoverable_map.get(thread_id)
    unrecoverable_kind = (
        _infer_unrecoverable_kind(unrec_info)
        if unrec_info
        else "internal_project_blocked"
        if internal_project_blocked
        else "session_policy_blocked"
        if session_policy_blocked
        else "context_wall"
        if context_wall_hit
        else "capped_100"
        if (capped_100 and assistant_rounds < min_assistant_rounds)
        else ""
    )
    local_secret_warning = bool(secret_hit_lines > 0 and not relay_secret_rejected)

    reasons: list[str] = []
    if skip_subagent and is_subagent:
        reasons.append("子代理内部线程(source=subagent)，已按 --skip-subagent 跳过")
    elif running:
        reasons.append(f"会话正在运行中({running_reason})")
    elif unrec_info:
        reasons.append(f"已标记不可恢复({unrec_info.get('reason', '')})")
    elif relay_secret_rejected or secret_hit_lines > 0:
        if relay_secret_rejected:
            reasons.append("中转站已拒收密钥/认证头/违规，错误原文已隐藏")
        if secret_hit_lines > 0:
            reasons.append(f"疑似命中密钥/凭据/认证头({secret_hit_lines}行)")
    elif assistant_rounds == 0:
        reasons.append("助手 0 轮(中转站不计入/太短不计)，无需消耗并发槽位回补")
    elif capped_100:
        if assistant_rounds < min_assistant_rounds:
            reasons.append("已达单会话上限(80轮/95次调用)且未满标，无法继续")
    elif internal_project_blocked:
        reasons.append("站方检测到企业内部项目/内网特征，已停止继续使用，不可 resume")
    elif session_policy_blocked:
        reasons.append("该会话已被中转站安全策略单独屏蔽（不影响其他会话），不可继续 resume")
    elif context_wall_hit:
        reasons.append("已触及中转站上下文压缩墙，无法继续 resume")
    else:
        if needs_review:
            reasons.append(f"末轮需核对({tail_kind}, {tail_error or last_meaningful_kind})")
        elif unclosed:
            reasons.append(f"末回合未闭合(started={task_started},complete={task_complete})")
        elif incomplete_tail:
            reasons.append(f"末尾助手回复未完整结束(停在 {last_meaningful_kind})")
        if missing_tool_count > 0:
            reasons.append(f"工具执行结果缺失({missing_tool_count}个)")
        if user_turns < min_user_turns:
            reasons.append(f"用户有效轮数不足({user_turns}<{min_user_turns})")
        if assistant_rounds < min_assistant_rounds:
            reasons.append(
                f"助手回复轮数不足({assistant_rounds}<{min_assistant_rounds},差{min_assistant_rounds - assistant_rounds}轮)"
            )
        if assistant_rounds > max_assistant_rounds:
            reasons.append(f"超出上限({assistant_rounds}>{max_assistant_rounds})")

    if skip_subagent and is_subagent:
        status = "SUBAGENT_SKIP"
        resumable = False
        advice = "内部子代理 rollout（--skip-subagent 已开启），自动跳过。"
    elif running:
        status = "RUNNING"
        resumable = False
        advice = "该会话正在执行中！占 1 个并发槽位，严禁重入 resume 或强杀进程。"
    elif relay_secret_rejected or secret_hit_lines > 0:
        status = "SECRET_TAINTED"
        resumable = False
        advice = "命中密钥/认证头/违规拦截，永久禁止续跑；清理敏感文件后新开会话。"
    elif unrec_info or internal_project_blocked or session_policy_blocked or context_wall_hit or (capped_100 and assistant_rounds < min_assistant_rounds):
        status = "UNRECOVERABLE"
        resumable = False
        advice = (
            "该会话命中「检测到企业内部项目」拦截，已永久停用跳过；请清理项目特征后新开会话。"
            if internal_project_blocked or unrecoverable_kind == "internal_project_blocked"
            else "该会话已被中转站安全策略单独屏蔽（不影响其他会话），自动跳过并请新开会话。"
            if session_policy_blocked or unrecoverable_kind == "session_policy_blocked"
            else "该会话已撞上下文压缩墙/单会话轮数调用上限或断裂工具历史，自动跳过避免浪费额度。"
        )
    elif assistant_rounds == 0:
        status = "ZERO_ROUND_SKIP"
        resumable = False
        advice = "助手 0 轮（站方不计入/太短不计），自动跳过不浪费并发槽位。"
    elif capped_100 and assistant_rounds >= min_assistant_rounds:
        status = "OK"
        resumable = False
        advice = "已达单会话上限(80助手轮/95次调用)且已达标，封存即可，新开会话继续。"
    elif needs_review:
        status = "REVIEW_REQUIRED"
        resumable = False
        advice = "末轮证据不足或发生非断流错误，先核对原任务，不自动重试。"
    elif len(reasons) == 0:
        status = "OK"
        resumable = False
        advice = "本地检查通过，不自动续跑。实际判卷以站方为准。"
    elif interrupted or missing_tool_count > 0:
        status = "INTERRUPTED_RESUMABLE"
        resumable = bool(thread_id)
        advice = (
            f"进程已退出/重启导致未闭合(缺工具={missing_tool_count})：可原地 resume 试救一次；"
            "若中转站拒收不闭合工具历史会自动加入 UNRECOVERABLE 跳过。"
        )
    else:
        status = "NEED_RESUME"
        resumable = bool(thread_id)
        advice = "本地估计未达下限。先核对站方结果及未完成工作，已完工的会话不要为凑轮数续跑。"

    return {
        "file": str(path),
        "file_size": file_size,
        "mtime_ns": static_rec["mtime_ns"],
        "duplicate_files": 1,
        "is_subagent": is_subagent,
        "mtime": mtime,
        "mtime_str": mtime_str,
        "idle_seconds": int(max(0.0, time.time() - mtime)),
        "thread_id": thread_id,
        "cwd": cwd,
        "session_model": str(static_rec.get("session_model") or ""),
        "model_switched": bool(static_rec.get("model_switched", False)),
        "user_turns": user_turns,
        "assistant_rounds": assistant_rounds,
        "api_rounds": api_rounds,
        "tool_burst_rounds": tool_burst_rounds,
        "last_input_tokens": last_input_tokens,
        "handoff_recommended": handoff_recommended,
        "handoff_reason": handoff_reason,
        "ended_on_429": ended_on_429,
        "requested_min_user_turns": requested_min_user_turns,
        "effective_min_user_turns": min_user_turns,
        "requested_min_assistant_rounds": requested_min_rounds,
        "effective_min_assistant_rounds": min_assistant_rounds,
        "round_source": round_source,
        "task_started": task_started,
        "task_complete": task_complete,
        "running": running,
        "running_reason": running_reason,
        "interrupted": interrupted,
        "incomplete_tail": incomplete_tail,
        "missing_tool_count": missing_tool_count,
        "secret_hit_lines": secret_hit_lines,
        "relay_secret_rejected": relay_secret_rejected,
        "local_secret_warning": local_secret_warning,
        "internal_project_blocked": internal_project_blocked,
        "capped_100": capped_100,
        "context_wall_hit": context_wall_hit,
        "unrecoverable_kind": unrecoverable_kind,
        "last_event": last_event_type,
        "tail_kind": tail_kind,
        "tail_error": tail_error,
        "terminal_event": terminal_event,
        "last_meaningful_kind": last_meaningful_kind,
        "in_open_turn": in_open_turn,
        "failed_empty_turns": static_rec["failed_empty_turns"],
        "turn_has_output": static_rec["turn_has_output"],
        "last_turn_usage_events": static_rec["last_turn_usage_events"],
        "status": status,
        "qualified": status == "OK",
        "resumable": resumable,
        "reasons": reasons,
        "advice": advice,
    }


def copy_end_kind(record: dict[str, Any]) -> str:
    """Classify the end of one copy independently of local round estimates."""
    last = record.get("last_event", "").split(":")[-1]
    if last == "turn_aborted":
        return "aborted"
    if record.get("tail_error") == "rate_limit":
        return "rate_limit"
    if record.get("in_open_turn"):
        return "open"
    if record.get("missing_tool_count"):
        return "missing_tool_output"
    if (last == "task_complete" and record.get("in_open_turn") is False
            and record.get("missing_tool_count") == 0 and record.get("tail_error") == ""
            and record.get("last_meaningful_kind") == "assistant_message"):
        return "clean_finish"
    return "unresolved"


def dedupe_records_by_thread(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 thread_id 合并同一会话的多份 rollout 副本（0.177.4 每次 resume 都会生成新副本）：
    - 任一副本为 SECRET_TAINTED -> 整个 thread_id 永久染毒禁跑
    - 否则任一副本为 RUNNING -> 整个 thread_id 标记运行中占位
    - 否则任一副本为 SUBAGENT_SKIP -> 整个 thread_id 自动跳过
    - 否则选取进度最完整/最新的副本作为唯一权威状态（若非 OK 且任一副本已 UNRECOVERABLE 则保持不可恢复）
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for r in records:
        tid = str(r.get("thread_id") or "").strip().lower()
        key = tid if tid else f"__file__:{r.get('file', '')}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)

    merged: list[dict[str, Any]] = []
    for key in order:
        grp = groups[key]
        if len(grp) == 1:
            merged.append(grp[0])
            continue

        def _completeness(rec: dict[str, Any]) -> tuple[int, int, int, int, float]:
            return (
                int(rec.get("assistant_rounds") or 0),
                int(rec.get("task_complete") or 0),
                1 if rec.get("status") == "OK" else 0,
                int(rec.get("file_size") or 0),
                float(rec.get("mtime") or 0.0),
            )

        best = dict(max(grp, key=_completeness))
        tainted_copy = next((x for x in grp if x.get("status") == "SECRET_TAINTED"), None)
        running_copy = next((x for x in grp if x.get("status") == "RUNNING"), None)
        unrec_copy = next((x for x in grp if x.get("status") == "UNRECOVERABLE"), None)

        if tainted_copy is not None:
            any_relay_secret = any(bool(x.get("relay_secret_rejected")) for x in grp)
            max_secret_hits = max(int(x.get("secret_hit_lines") or 0) for x in grp)
            best["status"] = "SECRET_TAINTED"
            best["qualified"] = False
            best["resumable"] = False
            best["reasons"] = list(tainted_copy.get("reasons") or ["任一历史副本命中密钥/认证头拦截"])
            best["advice"] = tainted_copy.get("advice", best.get("advice", ""))
            best["secret_hit_lines"] = max_secret_hits
            best["relay_secret_rejected"] = any_relay_secret
            best["local_secret_warning"] = bool(max_secret_hits > 0 and not any_relay_secret)
            if any(bool(x.get("incomplete_tail")) for x in grp):
                best["incomplete_tail"] = True
        elif running_copy is not None:
            best["status"] = "RUNNING"
            best["qualified"] = False
            best["resumable"] = False
            best["running"] = True
            best["running_reason"] = running_copy.get("running_reason", "")
            best["reasons"] = list(running_copy.get("reasons") or ["会话正在运行中"])
            best["advice"] = running_copy.get("advice", best.get("advice", ""))
        elif unrec_copy is not None and best.get("status") != "OK":
            best["status"] = "UNRECOVERABLE"
            best["qualified"] = False
            best["resumable"] = False
            best["reasons"] = list(unrec_copy.get("reasons") or ["不可恢复会话"])
            best["advice"] = unrec_copy.get("advice", best.get("advice", ""))
            best["unrecoverable_kind"] = unrec_copy.get("unrecoverable_kind") or best.get("unrecoverable_kind", "")
            best["capped_100"] = any(bool(x.get("capped_100")) for x in grp)
            best["context_wall_hit"] = any(bool(x.get("context_wall_hit")) for x in grp)

        elif best.get("status") not in ("UNRECOVERABLE", "SUBAGENT_SKIP"):
            # Never add counts across copies. An older OK is useful evidence only if the
            # latest short copy actually closed. On equal mtimes, unresolved evidence wins.
            def latest_key(x: dict[str, Any]) -> tuple[int, bool, bool]:
                needs_check = x["status"] in ("NEED_RESUME", "INTERRUPTED_RESUMABLE", "REVIEW_REQUIRED")
                unresolved = needs_check and not (
                    x["status"] == "NEED_RESUME" and copy_end_kind(x) == "clean_finish"
                )
                return (x.get("mtime_ns", int(x["mtime"] * 1e9)), unresolved, needs_check)

            newest = max(grp, key=latest_key)
            passed = [x for x in grp if x["status"] == "OK"]
            if newest["status"] == "OK" and best["status"] != "OK":
                best = dict(newest)
            elif passed and newest["status"] in ("NEED_RESUME", "INTERRUPTED_RESUMABLE", "REVIEW_REQUIRED"):
                end_kind = copy_end_kind(newest)
                if newest["status"] == "NEED_RESUME" and end_kind == "clean_finish":
                    best = dict(max(passed, key=_completeness))
                    best.update(closed_copy_resolved=True,
                                latest_copy_rounds=newest["assistant_rounds"],
                                advice="同线程已有本地达标副本，最新短副本已正常收尾。未合计轮数，不自动续跑。")
                else:
                    best = dict(newest)
                    best.update(status="REVIEW_REQUIRED", qualified=False, resumable=False,
                                tail_kind="copy_conflict", interrupted=False,
                                reasons=["同线程存在本地达标副本，但最近的记录含未解决异常"],
                                advice="核对最新任务的实际结果，禁止根据旧副本自动重跑。")

        best["duplicate_files"] = len(grp)
        merged.append(best)

    merged.sort(key=lambda x: float(x.get("mtime") or 0.0), reverse=True)
    return merged


RE_ROLLOUT_TS = re.compile(r"rollout-(\d{4})-(\d{2})-(\d{2})T(\d{2})-(\d{2})-(\d{2})")


def parse_rollout_filename_ts(path: pathlib.Path) -> float | None:
    """从 Codex 原生文件名 rollout-YYYY-MM-DDTHH-MM-SS-...jsonl 提取真实创建时间，防止 cp 合并刷新 mtime 导致陈年老会话混入。"""
    m = RE_ROLLOUT_TS.search(path.name)
    if not m:
        return None
    try:
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
        return time.mktime((y, mo, d, hh, mm, ss, 0, 0, -1))
    except Exception:
        return None


ROLLOUT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _rollout_key(path: pathlib.Path) -> str:
    # Native CLI names contain a full UUID. Renamed copies normally start with session_meta.
    match = ROLLOUT_ID.search(path.name)
    if match:
        return match.group().lower()
    try:
        with path.open("rb") as stream:
            first = json.loads(stream.readline(1024 * 1024))
        if isinstance(first, dict) and first.get("type") == "session_meta":
            return str(first["payload"]["id"]).strip().lower()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ""


def find_rollouts(sessions_dir: pathlib.Path, hours: float, *,
                  window_paths: set[pathlib.Path] | None = None,
                  thread_id: str | None = None) -> list[pathlib.Path]:
    """Window selects threads. Once selected, use the same copies as check and resume."""
    if not sessions_dir.exists():
        return []
    now = time.time()
    cutoff = now - hours * 3600.0
    fn_cutoff = cutoff - 86400.0
    target = thread_id.strip().lower() if thread_id is not None else None
    if target == "":
        return []
    direct = window_paths if window_paths is not None else set()
    chosen = set()
    index = []
    for path in sessions_dir.rglob("rollout-*.jsonl"):
        key = _rollout_key(path)
        if target is not None and key != target:
            continue
        try:
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            continue
        fn_ts = parse_rollout_filename_ts(path)
        if hours <= 0 or (mtime >= cutoff and (fn_ts is None or fn_ts >= fn_cutoff)):
            direct.add(path)
            if key:
                chosen.add(key)
        index.append((mtime, path, key))
    return [p for _, p, key in sorted(index, reverse=True) if p in direct or key in chosen]


def find_all_by_thread_id(sessions_dir: pathlib.Path, thread_id: str) -> list[pathlib.Path]:
    return find_rollouts(sessions_dir, 0, thread_id=thread_id)


def find_by_thread_id(sessions_dir: pathlib.Path, thread_id: str) -> pathlib.Path | None:
    found = find_all_by_thread_id(sessions_dir, thread_id)
    return found[0] if found else None


def inspect_thread_paths(
    paths: list[pathlib.Path],
    codex_home: str | None = None,
    min_user_turns: int = 1,
    min_assistant_rounds: int = 15,
    active_grace_sec: int = 300,
    after_reboot: bool = False,
    skip_subagent: bool = False,
    handoff_rounds: int = DEFAULT_HANDOFF_ROUNDS,
    handoff_tokens: int = DEFAULT_HANDOFF_TOKENS,
    enforce_min_rounds: bool = False,
    enforce_window_min: float = 0.0,
) -> dict[str, Any]:
    active_procs = get_active_codex_processes()
    unnamed_cnt = count_unnamed_exec_procs(active_procs)
    unrec_map = load_unrecoverable(codex_home)
    recs = [
        inspect_rollout(
            p,
            codex_home=codex_home,
            min_user_turns=min_user_turns,
            min_assistant_rounds=min_assistant_rounds,
            active_procs=active_procs,
            unnamed_exec_count=unnamed_cnt,
            unrecoverable_map=unrec_map,
            active_grace_sec=active_grace_sec,
            after_reboot=after_reboot,
            skip_subagent=skip_subagent,
            handoff_rounds=handoff_rounds,
            handoff_tokens=handoff_tokens,
            enforce_min_rounds=enforce_min_rounds,
            enforce_window_min=enforce_window_min,
        )
        for p in paths
    ]
    merged = dedupe_records_by_thread(recs)
    apply_reviews(merged, recs, codex_home)
    return merged[0]


# ---------------- 子命令 ----------------

def cmd_scan(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    active_procs = get_active_codex_processes()
    unnamed_cnt = count_unnamed_exec_procs(active_procs)
    unrec_map = load_unrecoverable(args.codex_home)
    scan_cache = load_scan_cache(args.codex_home)
    cache_dirty = [False]
    files = find_rollouts(sessions_dir, args.hours)
    raw_records = [
        inspect_rollout(
            p,
            codex_home=args.codex_home,
            min_user_turns=args.min_user_turns,
            min_assistant_rounds=args.min_assistant_rounds,
            active_procs=active_procs,
            unnamed_exec_count=unnamed_cnt,
            unrecoverable_map=unrec_map,
            active_grace_sec=args.active_grace_sec,
            skip_subagent=args.skip_subagent,
            scan_cache=scan_cache,
            cache_dirty_out=cache_dirty,
            handoff_rounds=args.handoff_rounds,
            handoff_tokens=args.handoff_tokens,
            enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)),
            enforce_window_min=float(getattr(args, "enforce_window_min", 0.0) or 0.0),
        )
        for p in files
    ]
    if cache_dirty[0]:
        save_scan_cache(args.codex_home, scan_cache)
    records = dedupe_records_by_thread(raw_records)
    apply_reviews(records, raw_records, args.codex_home)
    if args.only_unqualified:
        records = [r for r in records if not r.get("qualified") and r.get("status") not in ("UNRECOVERABLE", "SUBAGENT_SKIP", "ZERO_ROUND_SKIP")]
    if args.skip_running:
        records = [r for r in records if not r.get("running")]

    if args.json:
        print(
            json.dumps(
                {
                    "boot_id": get_boot_id(),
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
        f"扫描目录: {sessions_dir} (boot={get_boot_id()[:16]}, 近 {args.hours:g} 小时, "
        f"共 {len(records)} 条, 存活 codex 进程: {len(active_procs)})"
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


# Site verdicts supplied by an operator with an exact binding. The scanner never
# obtains browser sessions, infers a verdict from counters, or matches on time.
VERDICTS = ("pass", "excluded", "exempt", "pending", "fail", "interrupted")
RESPONSE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{7,127}$")


def lookup_response_id(sessions_dir: pathlib.Path, response_id: str) -> dict[str, Any]:
    """Exact reverse lookup from token_usage_record.payload.response_id to a unique 36-char thread_id."""
    rid = str(response_id or "").strip()
    if not RESPONSE_ID_RE.fullmatch(rid) or detect_secret_hits(rid) > 0:
        return {
            "valid": False,
            "matched": False,
            "ambiguous": False,
            "inconsistent": False,
            "thread_id": "",
            "unique_thread_count": 0,
            "matched_files": 0,
            "matched_records": 0,
        }
    if not sessions_dir.exists():
        return {
            "valid": True,
            "matched": False,
            "ambiguous": False,
            "inconsistent": False,
            "thread_id": "",
            "unique_thread_count": 0,
            "matched_files": 0,
            "matched_records": 0,
        }

    needle = rid.encode("utf-8")
    marker = b'"token_usage_record"'
    matched_tids: set[str] = set()
    matched_paths: set[pathlib.Path] = set()
    matched_records = 0
    inconsistent = False

    for path in sorted(sessions_dir.rglob("rollout-*.jsonl")):
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        file_tid: str | None = None
        try:
            with path.open("rb") as stream:
                for raw_line in stream:
                    if needle not in raw_line or marker not in raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "token_usage_record":
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict) or payload.get("response_id") != rid:
                        continue
                    matched_records += 1
                    matched_paths.add(path)
                    if file_tid is None:
                        file_tid = _rollout_key(path)
                    rec_tids: set[str] = set()
                    for field in ("thread_id", "session_id"):
                        raw_val = payload.get(field)
                        if raw_val is not None and str(raw_val).strip():
                            val = str(raw_val).strip().lower()
                            if not ROLLOUT_ID.fullmatch(val):
                                inconsistent = True
                            else:
                                rec_tids.add(val)
                    if file_tid:
                        if not ROLLOUT_ID.fullmatch(file_tid):
                            inconsistent = True
                        else:
                            rec_tids.add(file_tid)
                    if len(rec_tids) != 1:
                        inconsistent = True
                    else:
                        matched_tids.add(next(iter(rec_tids)))
        except OSError:
            continue

    unique_tids = sorted(matched_tids)
    ambiguous = len(unique_tids) > 1
    matched = len(unique_tids) == 1 and not inconsistent
    return {
        "valid": True,
        "matched": matched,
        "ambiguous": ambiguous,
        "inconsistent": inconsistent,
        "thread_id": unique_tids[0] if matched else "",
        "unique_thread_count": len(unique_tids),
        "matched_files": len(matched_paths),
        "matched_records": matched_records,
    }


def cmd_find_response(args: argparse.Namespace) -> int:
    """Resolve an exact token_usage_record.payload.response_id to a unique local thread_id (read-only)."""
    sessions_dir = resolve_sessions_dir(args.codex_home)
    lookup = lookup_response_id(sessions_dir, args.response_id)
    if not lookup["valid"]:
        print("ERROR: 无效的 response_id（需 8~128 位精确响应号，且不可包含密钥特征）。", file=sys.stderr)
        return 4

    if lookup["ambiguous"] or lookup["inconsistent"]:
        out = {
            "matched": False,
            "ambiguous": lookup["ambiguous"],
            "inconsistent": lookup["inconsistent"],
            "unique_thread_count": lookup["unique_thread_count"],
            "matched_files": lookup["matched_files"],
            "matched_records": lookup["matched_records"],
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(
                f"AMBIGUOUS/INCONSISTENT: 匹配到 {lookup['unique_thread_count']} 个线程"
                f"（inconsistent={lookup['inconsistent']}，文件={lookup['matched_files']}），拒绝自动配对。",
                file=sys.stderr,
            )
        return 10

    if not lookup["matched"]:
        out = {
            "matched": False,
            "ambiguous": False,
            "inconsistent": False,
            "unique_thread_count": 0,
            "matched_files": 0,
            "matched_records": 0,
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("NOT FOUND: 当前 CODEX_HOME 下未找到包含该精确 response_id 的 token_usage_record。", file=sys.stderr)
        return 4

    tid = lookup["thread_id"]
    paths = find_all_by_thread_id(sessions_dir, tid)
    if not paths:
        print("ERROR: 反查到线程号但未找到对应 rollout 文件。", file=sys.stderr)
        return 4
    rec = inspect_thread_paths(
        paths,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
        skip_subagent=args.skip_subagent,
    )
    if str(rec.get("thread_id", "")).lower() != tid or rec.get("duplicate_files") != len(paths):
        print("INCONSISTENT: 反查线程的副本元信息不一致，拒绝自动配对。", file=sys.stderr)
        return 10

    out = {
        "matched": True,
        "ambiguous": False,
        "inconsistent": False,
        "thread_id": tid,
        "matched_files": lookup["matched_files"],
        "matched_records": lookup["matched_records"],
        "duplicate_files": rec.get("duplicate_files", 1),
        "status": rec["status"],
        "site_verdict": rec["site_verdict"],
        "review_hold": rec.get("review_hold", ""),
        "assistant_rounds": rec["assistant_rounds"],
        "api_rounds": rec["api_rounds"],
        "tail_kind": rec.get("tail_kind", ""),
        "missing_tool_count": rec["missing_tool_count"],
        "running": rec["running"],
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            f"[MATCHED] thread_id={tid} | status={rec['status']} | site_verdict={rec['site_verdict']} | "
            f"a={rec['assistant_rounds']} api={rec['api_rounds']} | 命中副本={lookup['matched_files']}/{rec.get('duplicate_files', 1)}"
        )
    return 0


def review_path(home: str | None, tid: str) -> pathlib.Path:
    if not ROLLOUT_ID.fullmatch(tid):
        raise ValueError("必须使用完整线程号")
    return resolve_guard_dir(home) / "reviews" / (tid.lower() + ".json")


def revision_for(copies: list[dict[str, Any]]) -> str:
    metadata = sorted((r["file"], r["file_size"], r["mtime_ns"]) for r in copies)
    return hashlib.sha256(json.dumps(metadata).encode()).hexdigest()


def _write_review(path: pathlib.Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            json.dump(value, stream, sort_keys=True)
        os.replace(tmp, path)
    finally:
        pathlib.Path(tmp).unlink(missing_ok=True)


def _read_review(path: pathlib.Path, tid: str, revision: str) -> tuple[str, str]:
    try:
        row = json.loads(path.read_text(encoding="utf8"))
        if (not isinstance(row, dict) or row.get("thread_id") != tid or row.get("verdict") not in VERDICTS
                or type(row.get("unfinished")) is not bool or not isinstance(row.get("revision"), str)):
            return "invalid", "invalid_review"
        verdict = row["verdict"]
        if verdict != "interrupted":
            return verdict, "site_" + verdict
        if row["revision"] != revision:
            return verdict, "review_stale"
        issued = row.get("reviewed_at")
        if type(issued) is not int or not 0 <= time.time() - issued < 86400:
            return verdict, "review_expired"
        if not row["unfinished"]:
            return verdict, "no_confirmed_work"
        if path.with_suffix("." + revision + ".used").exists():
            return verdict, "already_attempted"
        return verdict, ""
    except FileNotFoundError:
        return "unknown", ""
    except (OSError, ValueError):
        return "invalid", "invalid_review"


def _is_reviewable_interrupted(rec: dict[str, Any]) -> bool:
    if rec.get("status") == "INTERRUPTED_RESUMABLE":
        return True
    return (
        rec.get("status") == "REVIEW_REQUIRED"
        and rec.get("tail_kind") in REVIEWABLE_INTERRUPTED_TAIL_KINDS
        and not rec.get("relay_secret_rejected")
        and not rec.get("capped_100")
        and not rec.get("context_wall_hit")
    )


def apply_reviews(records: list[dict[str, Any]], raw: list[dict[str, Any]], home: str | None) -> None:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in raw:
        tid = str(item.get("thread_id") or "").lower()
        if tid:
            groups.setdefault(tid, []).append(item)
    for r in records:
        tid = str(r.get("thread_id") or "").lower()
        if not ROLLOUT_ID.fullmatch(tid):
            r.update(site_verdict="unknown", review_hold="invalid_thread")
            continue
        revision = revision_for(groups[tid])
        verdict, hold = _read_review(review_path(home, tid), tid, revision)
        r.update(site_verdict=verdict, review_hold=hold, review_revision=revision)
        if hold:
            r["resumable"] = False
            r["advice"] = f"复核限制 {hold}，不执行恢复。"
        elif (
            verdict == "interrupted"
            and r.get("status") == "REVIEW_REQUIRED"
            and _is_reviewable_interrupted(r)
            and not r.get("missing_tool_count")
            and not r.get("ended_on_429")
            and r.get("tail_error") not in ("auth", "cancelled", "missing_env")
            and not r.get("handoff_recommended")
        ):
            r["resumable"] = True
            r["advice"] = "已人工核实站方中断且原任务未完工，允许按当前快照安全恢复一次。"


def cmd_record_review(args: argparse.Namespace) -> int:
    """Record an independently verified pairing. Never execute work here."""
    raw_tid = (getattr(args, "thread_id", None) or "").strip()
    raw_rid = (getattr(args, "response_id", None) or "").strip()
    if bool(raw_tid) == bool(raw_rid):
        print("必须二选一提供完整线程号或 --response-id。", file=sys.stderr)
        return 4
    if args.unfinished and args.verdict != "interrupted":
        print("仅明确中断可标记未完工。", file=sys.stderr)
        return 4

    home = args.codex_home
    if raw_rid:
        lookup = lookup_response_id(resolve_sessions_dir(home), raw_rid)
        if not lookup["valid"]:
            print("无效的 response_id（需 8~128 位精确响应号，且不可包含密钥特征）。", file=sys.stderr)
            return 4
        if lookup["ambiguous"] or lookup["inconsistent"]:
            print("response_id 对应多个线程或副本元信息不一致，拒绝自动绑定。", file=sys.stderr)
            return 10
        if not lookup["matched"]:
            print("未在本地 token_usage_record 中找到该精确 response_id，未记录。", file=sys.stderr)
            return 4
        tid = lookup["thread_id"]
    else:
        tid = raw_tid.lower()
        if not ROLLOUT_ID.fullmatch(tid):
            print("需要完整线程号；仅明确中断可标记未完工。", file=sys.stderr)
            return 4
    paths = find_all_by_thread_id(resolve_sessions_dir(home), tid)
    if not paths:
        return 4
    rec = inspect_thread_paths(
        paths,
        codex_home=home,
        handoff_rounds=getattr(args, "handoff_rounds", DEFAULT_HANDOFF_ROUNDS),
        handoff_tokens=getattr(args, "handoff_tokens", DEFAULT_HANDOFF_TOKENS),
    )
    if (str(rec.get("thread_id", "")).lower() != tid or rec.get("duplicate_files") != len(paths)
            or not rec.get("review_revision")):
        print("线程副本不一致或不可读，未记录。", file=sys.stderr)
        return 4
    if rec["running"]:
        return 6
    if rec["site_verdict"] in ("pass", "excluded", "exempt") and args.verdict != rec["site_verdict"]:
        print("已确认的终态不能通过此命令重新开放。", file=sys.stderr)
        return 10
    if args.unfinished and (not _is_reviewable_interrupted(rec) or rec["missing_tool_count"]
                            or rec["ended_on_429"] or rec["tail_error"] in ("auth", "cancelled", "missing_env")
                            or rec.get("handoff_recommended")):
        print("没有可安全继续的中断记录（或已接近 100 轮/250K 墙，建议写 HANDOFF.md 开新会话），未创建恢复许可。", file=sys.stderr)
        return 10
    locked, _ = acquire_thread_lock(home, tid)
    if not locked:
        return 6
    try:
        path = review_path(home, tid)
        if args.unfinished:
            if path.with_suffix("." + rec["review_revision"] + ".used").exists():
                print("SKIP [already_attempted]: 该快照已尝试，本次没有重新授权。", file=sys.stderr)
                return 10
            try:
                current = []
                for p in find_all_by_thread_id(resolve_sessions_dir(home), tid):
                    st = p.stat()
                    current.append({"file": str(p), "file_size": st.st_size, "mtime_ns": st.st_mtime_ns})
            except OSError:
                return 6
            if revision_for(current) != rec["review_revision"]:
                print("SKIP: 复核期间记录已变化，需要重新核对。", file=sys.stderr)
                return 6
        now, _ = _read_review(path, tid, rec["review_revision"])
        if now != rec["site_verdict"]:
            return 10
        _write_review(path, {"thread_id": tid, "revision": rec["review_revision"],
                             "verdict": args.verdict, "unfinished": args.unfinished,
                             "reviewed_at": int(time.time())})
    finally:
        release_thread_lock(home, tid)
    print("已在本地记录核对结果，未启动任何任务。")
    return 0


def resume_hold_reason(
    record: dict[str, Any],
    args: argparse.Namespace,
    retry_state: dict[str, Any] | None = None,
) -> str:
    """Apply the same queue filters at planning time and immediately before resume."""
    if record.get("review_hold"):
        return record["review_hold"]
    verified_review_ok = bool(
        record.get("status") == "REVIEW_REQUIRED"
        and record.get("site_verdict") == "interrupted"
        and not record.get("review_hold")
        and record.get("resumable")
    )
    if record["status"] == "REVIEW_REQUIRED" and not verified_review_ok:
        return record["tail_kind"]
    if not record.get("resumable") or not record.get("thread_id"):
        return "not_resumable"
    if record.get("handoff_recommended"):
        return "handoff_recommended"
    cooldown_sec = float(getattr(args, "resume_cooldown_sec", 0.0) or 0.0)
    if cooldown_sec > 0.0 and retry_state:
        last_at = float(retry_state.get("last_attempt_at") or 0.0)
        if last_at > 0.0 and (time.time() - last_at) < cooldown_sec:
            return "resume_cooldown"
    finish_grace_sec = float(getattr(args, "finish_grace_sec", 0.0) or 0.0)
    if finish_grace_sec > 0.0 and record.get("status") == "NEED_RESUME":
        idle_sec = float(record.get("idle_seconds") or 0.0)
        if idle_sec < finish_grace_sec:
            return "finish_grace"
    rounds = record["assistant_rounds"]
    floor = int(
        record.get("effective_min_assistant_rounds")
        or effective_min_rounds(args.min_assistant_rounds, enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)))
    )
    user_floor = int(record.get("effective_min_user_turns") or 1)
    under_user_floor = int(record.get("user_turns") or 0) < user_floor
    fresh_short_min = float(getattr(args, "allow_fresh_short_min", 0.0) or 0.0)
    if args.interrupted_only and record["missing_tool_count"]:
        allow_mt = bool(getattr(args, "allow_under_floor_missing_tool_trial", False))
        api_rounds = int(record.get("api_rounds") or 0)
        idle_sec = float(record.get("idle_seconds") or 0.0)
        min_mt_idle = max(60.0, cooldown_sec)
        prior_attempts = int((retry_state or {}).get("total_attempts") or 0)
        can_trial_missing_tool = (
            allow_mt
            and not args.verified_only
            and rounds < floor
            and (api_rounds == 0 or api_rounds < floor)
            and idle_sec >= min_mt_idle
            and prior_attempts == 0
        )
        if not can_trial_missing_tool:
            return "missing_tool_output"
    if args.interrupted_only and record.get("ended_on_429"):
        allow_429 = bool(getattr(args, "allow_under_floor_429_rescue", False))
        api_rounds = int(record.get("api_rounds") or 0)
        idle_sec = float(record.get("idle_seconds") or 0.0)
        min_429_idle = max(60.0, cooldown_sec)
        can_rescue_429 = (
            allow_429
            and not args.verified_only
            and rounds < floor
            and (api_rounds == 0 or api_rounds < floor)
            and idle_sec >= min_429_idle
        )
        if not can_rescue_429:
            return "check_rate_limit"
    if args.verified_only and record["status"] in ("INTERRUPTED_RESUMABLE", "REVIEW_REQUIRED") and record.get("site_verdict") != "interrupted":
        return "no_verified_verdict"
    if args.only_under_target and rounds >= floor and not under_user_floor:
        return "at_or_above_floor"
    if args.interrupted_only:
        if record["status"] == "NEED_RESUME" and fresh_short_min > 0.0 and not args.verified_only:
            # 仅放行仍在站方 30 分钟结算窗口内、且严格低于 15 轮的新鲜短会话；
            # 严禁重跑已满 15 轮会话、已过结算窗口的老短会话，且绝不降级缺工具/429 保护。
            if rounds >= floor:
                return "at_or_above_floor"
            idle_sec = float(record.get("idle_seconds") or 0.0)
            if idle_sec > fresh_short_min * 60.0:
                return "closed_short_expired"
        elif record["status"] != "INTERRUPTED_RESUMABLE" and not verified_review_ok:
            return "no_interruption"
    if args.only_under_target and record["api_rounds"] >= floor and not under_user_floor:
        # 两种本地估计分居下限两侧，不能由工具批次数单方面决定自动续跑。
        return "estimates_disagree"
    return ""


def _short_thread(tid: str) -> str:
    return tid[:12] if ROLLOUT_ID.fullmatch(tid) else "unknown"


def _tail_evidence(r: dict[str, Any]) -> dict[str, Any]:
    # Whitelist the names exported in the shareable report, never arbitrary event data.
    last = r.get("last_event", "").split(":")[-1]
    if last not in {"task_complete", "task_started", "turn_aborted", "task_failed", "error",
                    "stream_error", "token_count", "token_usage_record", "agent_message",
                    "message", "reasoning", "function_call", "function_call_output",
                    "custom_tool_call", "custom_tool_call_output", "item_completed"}:
        last = "other"
    return {"status": r["status"], "kind": r.get("tail_kind", ""), "last": last,
            "open": r.get("in_open_turn"), "missing": r.get("missing_tool_count"),
            "copies": r.get("duplicate_files", 1)}


def _build_plan_payload(args: argparse.Namespace, after_reboot: bool = False, purged_locks: int = 0) -> tuple[dict[str, Any], int]:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    brk = load_breaker(args.codex_home, args.max_concurrency)
    active_procs = get_active_codex_processes()
    unnamed_cnt = count_unnamed_exec_procs(active_procs)
    unrec_map = load_unrecoverable(args.codex_home)
    scan_cache = None if getattr(args, "audit_summary", False) else load_scan_cache(args.codex_home)
    cache_dirty = [False]
    window_paths: set[pathlib.Path] = set()
    files = find_rollouts(sessions_dir, args.hours, window_paths=window_paths)
    raw_records = [
        inspect_rollout(
            p,
            codex_home=args.codex_home,
            min_user_turns=args.min_user_turns,
            min_assistant_rounds=args.min_assistant_rounds,
            active_procs=active_procs,
            unnamed_exec_count=unnamed_cnt,
            unrecoverable_map=unrec_map,
            active_grace_sec=args.active_grace_sec,
            after_reboot=after_reboot,
            skip_subagent=args.skip_subagent,
            scan_cache=scan_cache,
            cache_dirty_out=cache_dirty,
            handoff_rounds=args.handoff_rounds,
            handoff_tokens=args.handoff_tokens,
            enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)),
            enforce_window_min=float(getattr(args, "enforce_window_min", 0.0) or 0.0),
        )
        for p in files
    ]
    if cache_dirty[0]:
        save_scan_cache(args.codex_home, scan_cache)
    records = dedupe_records_by_thread(raw_records)

    # Compare both views from the same parse, so an in-flight write cannot skew the comparison.
    window_records = dedupe_records_by_thread([
        rec for path, rec in zip(files, raw_records) if path in window_paths
    ])
    by_id = {r["thread_id"]: r for r in records if r.get("thread_id")}
    window_tail_counts: dict[str, int] = {}
    copy_changes = []
    for previous in window_records:
        if previous["status"] in ("INTERRUPTED_RESUMABLE", "REVIEW_REQUIRED"):
            kind = previous["tail_kind"]
            window_tail_counts[kind] = window_tail_counts.get(kind, 0) + 1
        tid = previous.get("thread_id")
        current = by_id.get(tid)
        if not current or current["duplicate_files"] == previous["duplicate_files"]:
            continue
        old, new = _tail_evidence(previous), _tail_evidence(current)
        if any(old[k] != new[k] for k in old if k != "copies"):
            copy_changes.append({"thread": _short_thread(tid), "window": old, "merged": new})

    apply_reviews(records, raw_records, args.codex_home)
    verdict_counts: dict[str, int] = {}
    for rec in records:
        verdict = rec["site_verdict"]
        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
    running_list = [r for r in records if r["status"] == "RUNNING"]
    reserved = active_resume_threads(args.codex_home)
    reserved_all = active_resume_threads_all_accounts(args.codex_home)
    slot_recs = list_active_concurrency_slots(args.codex_home)
    active_resume_slots = len(reserved)
    active_slots = max(len(running_list), occupied_slots(active_procs, reserved_all, slot_recs))
    effective_cap = min(args.max_concurrency, int(brk.get("recommended_max_concurrency") or args.max_concurrency))
    if after_reboot:
        # 云端重启刚恢复时采用保守冷启动并发（默认最多先放 5 路错峰探路，避免瞬间齐发 20 路撞 429）
        effective_cap = min(effective_cap, args.reboot_warmup_concurrency)

    floor = effective_min_rounds(
        args.min_assistant_rounds,
        enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)),
    )
    now_ts = time.time()

    def _deadline_sort_key(r: dict[str, Any]) -> tuple[int, int, int]:
        """Earliest-Deadline-First for Pirten's 30-minute settlement window:
        - Tier 0 (10~29 min old, approaching 30-min cliff): oldest first (earliest deadline first)
        - Tier 1 (<10 min old, still plenty of cushion): newest first
        - Tier 2 (>=29 min old, already past 30-min cliff): newest first
        """
        mt = float(r.get("mtime") or 0.0)
        age = max(0.0, now_ts - mt)
        bucket = int(mt // 60)
        rounds = int(r.get("assistant_rounds") or 0)
        round_tie = -rounds if rounds < floor else rounds
        if 600.0 <= age < 1740.0:
            return (0, bucket, round_tie)
        if age < 600.0:
            return (1, -bucket, round_tie)
        return (2, -bucket, round_tie)

    need_resume = sorted(
        [r for r in records if r["status"] == "NEED_RESUME"],
        key=lambda r: _deadline_sort_key(r),
    )
    interrupted_clean = sorted(
        [r for r in records if r["status"] == "INTERRUPTED_RESUMABLE" and r["missing_tool_count"] == 0],
        key=lambda r: (
            r["assistant_rounds"] >= floor,
            *_deadline_sort_key(r),
        ),
    )
    interrupted_missing = sorted(
        [r for r in records if r["status"] == "INTERRUPTED_RESUMABLE" and r["missing_tool_count"] > 0],
        key=lambda r: (
            r["assistant_rounds"] >= floor,
            r["missing_tool_count"],
            *_deadline_sort_key(r),
        ),
    )
    interrupted = interrupted_clean + interrupted_missing
    # 紧急优先级：无缺工具的最近中断单（站方不豁免且最易救活）> 干净短单 NEED_RESUME > 缺工具中断单
    candidates = interrupted_clean + need_resume + interrupted_missing
    under_target_candidates = sum(r["assistant_rounds"] < floor for r in candidates)
    buffer_count = sum(
        r["status"] == "OK" and floor <= r["assistant_rounds"] < args.min_assistant_rounds
        for r in records
    )
    dispatch_pool = []
    review_queue = []
    review_counts: dict[str, int] = {}
    tail_counts: dict[str, int] = {}
    conflict_counts: dict[str, int] = {}
    tail_report = []
    review_only = [r for r in records if r["status"] == "REVIEW_REQUIRED"]
    retry_map = load_thread_retry_map(args.codex_home)
    eligible_count = 0
    for r in candidates + review_only:
        r_tid = str(r.get("thread_id") or "").lower()
        reason = resume_hold_reason(r, args, retry_state=retry_map.get(r_tid))
        if not reason:
            eligible_count += 1
            if args.audit_only:
                reason = "audit_only"
        if r["tail_kind"]:
            kind = r["tail_kind"]
            tail_counts[kind] = tail_counts.get(kind, 0) + 1
            if kind == "copy_conflict":
                end_kind = copy_end_kind(r)
                conflict_counts[end_kind] = conflict_counts.get(end_kind, 0) + 1
            # 独立脱敏摘要不携带 cwd、完整线程号、消息、命令或报错原文。
            tid = r["thread_id"]
            tail_report.append({
                "thread": _short_thread(tid), **_tail_evidence(r), "error": r["tail_error"],
                "last_action": r["last_meaningful_kind"], "turn_has_output": r["turn_has_output"],
                "usage_events": r["last_turn_usage_events"], "empty_failures": r["failed_empty_turns"],
                "hold": reason, "site_verdict": r["site_verdict"],
                "a": r["assistant_rounds"], "api": r["api_rounds"],
            })
        if not reason:
            dispatch_pool.append(r)
            continue
        review_counts[reason] = review_counts.get(reason, 0) + 1
        review_queue.append({
            "thread_id": r["thread_id"], "status": r["status"], "hold_reason": reason,
            "assistant_rounds": r["assistant_rounds"], "api_rounds": r["api_rounds"],
            "missing_tool_count": r["missing_tool_count"],
        })

    max_resume_slots = int(getattr(args, "max_resume_slots", 0) or 0)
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
        if max_resume_slots > 0:
            resume_budget = min(free_slots, max(0, max_resume_slots - active_resume_slots))
        else:
            resume_budget = free_slots
        dispatch_resumes = dispatch_pool[:resume_budget]
        new_session_slots = max(0, free_slots - len(dispatch_resumes))
        exit_code = 0

    breakdown: dict[str, int] = {}
    secret_tainted_breakdown = {"relay_rejected": 0, "local_regex_only": 0, "local_regex_only_with_tail": 0}
    unrecoverable_breakdown: dict[str, int] = {}
    masked_interrupted_report: list[dict[str, Any]] = []
    for r in records:
        st_name = str(r.get("status") or "UNKNOWN")
        breakdown[st_name] = breakdown.get(st_name, 0) + 1
        has_tail_signal = bool(
            r.get("incomplete_tail")
            or r.get("in_open_turn")
            or int(r.get("missing_tool_count") or 0) > 0
            or r.get("tail_kind")
        )
        if st_name == "SECRET_TAINTED":
            if r.get("relay_secret_rejected"):
                secret_tainted_breakdown["relay_rejected"] += 1
            else:
                secret_tainted_breakdown["local_regex_only"] += 1
                if has_tail_signal:
                    secret_tainted_breakdown["local_regex_only_with_tail"] += 1
                    masked_interrupted_report.append({
                        "thread": _short_thread(str(r.get("thread_id") or "")),
                        "status": st_name,
                        "mask_reason": "local_regex_only",
                        "u": r["user_turns"],
                        "a": r["assistant_rounds"],
                        "api": r["api_rounds"],
                        "under_floor": r["assistant_rounds"] < floor,
                        **_tail_evidence(r),
                        "error": r["tail_error"],
                    })
        elif st_name == "UNRECOVERABLE":
            uk = str(r.get("unrecoverable_kind") or "other")
            unrecoverable_breakdown[uk] = unrecoverable_breakdown.get(uk, 0) + 1
            if has_tail_signal or uk == "retry_cap":
                masked_interrupted_report.append({
                    "thread": _short_thread(str(r.get("thread_id") or "")),
                    "status": st_name,
                    "mask_reason": uk,
                    "u": r["user_turns"],
                    "a": r["assistant_rounds"],
                    "api": r["api_rounds"],
                    "under_floor": r["assistant_rounds"] < floor,
                    **_tail_evidence(r),
                    "error": r["tail_error"],
                })

    payload = {
        "boot_id": get_boot_id(),
        "after_reboot_mode": after_reboot,
        "purged_stale_locks": purged_locks,
        "scanned_total_files": len(files),
        "outside_window_copies": len(files) - len(window_paths),
        "window_tail_counts": window_tail_counts,
        "copy_changes": copy_changes,
        "closed_copy_count": sum(1 for r in records if r.get("closed_copy_resolved")),
        "copy_conflict_counts": conflict_counts,
        "scanned_total_sessions": len(records),
        "duplicate_files_collapsed": max(0, len(files) - len(records)),
        "breakdown_by_status": breakdown,
        "breaker": brk,
        "requested_max_concurrency": args.max_concurrency,
        "effective_max_concurrency": effective_cap,
        "max_resume_slots": max_resume_slots,
        "active_slots": active_slots,
        "active_resume_slots": active_resume_slots,
        "free_slots": free_slots,
        "stagger_delay_sec": [2.0, 4.0] if after_reboot else [1.5, 3.0],
        "running_threads": [r["thread_id"] for r in running_list],
        "total_resumable_candidates": len(candidates),
        "under_target_candidates": under_target_candidates,
        "over_target_interrupted_candidates": sum(r["assistant_rounds"] >= floor for r in interrupted),
        "requested_min_assistant_rounds": args.min_assistant_rounds,
        "effective_min_assistant_rounds": floor,
        "buffer_only_count": buffer_count,
        "audit_only": args.audit_only,
        "verified_only": args.verified_only,
        "site_verdict_counts": verdict_counts,
        "handoff_recommended_count": sum(1 for r in records if r.get("handoff_recommended")),
        "interrupted_only": args.interrupted_only,
        "only_under_target": args.only_under_target,
        "review_counts": review_counts,
        "review_queue": review_queue,
        "eligible_resume_count": eligible_count,
        "tail_counts": tail_counts,
        "tail_report": tail_report,
        "secret_tainted_breakdown": secret_tainted_breakdown,
        "unrecoverable_breakdown": unrecoverable_breakdown,
        "masked_interrupted_count": len(masked_interrupted_report),
        "masked_interrupted_report": masked_interrupted_report,
        "dispatch_batch_size": len(dispatch_resumes),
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
        "deferred_resume_count": max(0, len(dispatch_pool) - len(dispatch_resumes)),
        "skipped_unrecoverable_count": breakdown.get("UNRECOVERABLE", 0),
        "skipped_zero_round_count": breakdown.get("ZERO_ROUND_SKIP", 0),
        "skipped_subagent_count": breakdown.get("SUBAGENT_SKIP", 0),
        "allow_new_session_slots": new_session_slots,
    }
    return payload, exit_code


def cmd_plan(args: argparse.Namespace) -> int:
    if args.audit_summary:
        args.audit_only = True
    payload, exit_code = _build_plan_payload(args, after_reboot=False, purged_locks=0)
    if args.audit_summary:
        keys = ("scanned_total_sessions", "outside_window_copies", "window_tail_counts",
                "tail_counts", "closed_copy_count", "copy_conflict_counts",
                "breakdown_by_status", "secret_tainted_breakdown", "unrecoverable_breakdown",
                "masked_interrupted_count", "masked_interrupted_report",
                "eligible_resume_count", "dispatch_batch_size",
                "verified_only", "site_verdict_counts", "handoff_recommended_count",
                "review_counts", "copy_changes", "tail_report")
        print(json.dumps({k: payload[k] for k in keys}, ensure_ascii=False, separators=(",", ":")))
    elif args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        brk = payload["breaker"]
        print(
            f"熔断器={brk['state']} | 并发上限={payload['effective_max_concurrency']}/{payload['requested_max_concurrency']} | "
            f"进行中占槽={payload['active_slots']} | 可用空槽={payload['free_slots']}"
        )
        if brk["state"] == "HALT_403":
            print(f"!!! 全局 403/401 硬停机：禁止一切新开与回补！原因: {brk.get('last_reason')}")
        elif brk["state"] == "COOLDOWN_429":
            wait_left = max(0, int(float(brk.get("cooldown_until") or 0) - time.time()))
            print(f"!!! 429 限流冷却中（剩余 {wait_left}s，并发已降至 {payload['effective_max_concurrency']}）。")
        else:
            print(
                f"本地候选={payload['total_resumable_candidates']}，回补下限={payload['effective_min_assistant_rounds']}，"
                f"仅观察={payload['buffer_only_count']}，待复核={len(payload['review_queue'])}（本轮派发 {payload['dispatch_batch_size']}，"
                f"队列延后 {payload['deferred_resume_count']}，跳过不可恢复 {payload['skipped_unrecoverable_count']}） | "
                f"状态分布={payload['breakdown_by_status']} | 剩余可新开槽位={payload['allow_new_session_slots']}"
            )
            for item in payload["dispatch_resume_queue"]:
                print(
                    f"  -> [优先回补] {item['thread_id']} ({item['status']}, "
                    f"用户={item['user_turns']} 助手={item['assistant_rounds']}, 缺工具={item['missing_tool_count']}, cwd={item['cwd']})"
                )
    return exit_code


def cmd_recover(args: argparse.Namespace) -> int:
    """云端电脑重启后的专用一键灾后恢复规划：自动清旧 boot_id 僵尸锁 + 忽略重启前 90s 假热写入 + 限速错峰救活。"""
    purged = purge_stale_locks(args.codex_home)
    payload, exit_code = _build_plan_payload(args, after_reboot=True, purged_locks=purged)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[云端重启恢复] 当前 boot_id={payload['boot_id']} | 已清理僵尸锁={purged} 个")
        print(
            f"冷启动并发上限={payload['effective_max_concurrency']}（错峰 {payload['stagger_delay_sec'][0]}~{payload['stagger_delay_sec'][1]}s） | "
            f"待复核={len(payload['review_queue'])} | 待恢复={len(payload['dispatch_resume_queue'])} | 延后={payload['deferred_resume_count']} | "
            f"已跳过不可恢复={payload['skipped_unrecoverable_count']}"
        )
        for item in payload["dispatch_resume_queue"]:
            print(
                f"  -> [重启救活] {item['thread_id']} ({item['status']}, "
                f"用户={item['user_turns']} 助手={item['assistant_rounds']}, 缺工具={item['missing_tool_count']})"
            )
    return exit_code


def run_doctor_report(codex_home: str | pathlib.Path | None, *, workdir: str | None = None) -> dict[str, Any]:
    """Read-only configuration & environment health check for Pirten / relay Codex setups (never prints secret values)."""
    home = resolve_codex_home(str(codex_home) if codex_home is not None else None)
    cfg_path = home / "config.toml"
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    info: list[dict[str, str]] = []

    cfg: dict[str, Any] = {}
    config_exists = cfg_path.is_file()
    if not config_exists:
        errors.append({"code": "missing_config", "message": "未找到 CODEX_HOME/config.toml，请先参考 templates/codex-config.example.toml 配置。"})
    else:
        try:
            cfg = _parse_toml_minimal(cfg_path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            errors.append({"code": "unreadable_config", "message": "无法读取 CODEX_HOME/config.toml。"})

    provider = str(cfg.get("model_provider") or "").strip()
    is_relay = bool(provider and provider.lower() != "openai")
    mode = "relay" if is_relay else "official_account"

    provider_cfg: dict[str, Any] = {}
    if is_relay:
        providers_map = cfg.get("model_providers") if isinstance(cfg.get("model_providers"), dict) else {}
        raw_pcfg = providers_map.get(provider)
        if isinstance(raw_pcfg, dict):
            provider_cfg = raw_pcfg
        else:
            errors.append({"code": "missing_provider_section", "message": f"未找到 [model_providers.{provider}] 配置节。"})

        wire_api = str(provider_cfg.get("wire_api") or "").strip()
        if wire_api != "responses":
            errors.append({"code": "wire_api_not_responses", "message": f"[model_providers.{provider}] 必须设置 wire_api = \"responses\"（当前: {wire_api or '未设置'}）。"})

        if provider_cfg.get("supports_websockets") is not True:
            warnings.append({"code": "websockets_disabled", "message": f"建议在 [model_providers.{provider}] 开启 supports_websockets = true（Pirten 官方推荐，降低长会话延迟与断流风险）。"})

        features = cfg.get("features") if isinstance(cfg.get("features"), dict) else {}
        if features.get("responses_websockets_v2") is not True:
            warnings.append({"code": "websockets_v2_disabled", "message": "建议在 [features] 中开启 responses_websockets_v2 = true 以兼容 WebSocket v2。"})

        if str(cfg.get("approvals_reviewer") or "").strip() != "user":
            warnings.append({"code": "missing_approvals_reviewer", "message": "建议在 config.toml 顶层设置 approvals_reviewer = \"user\"，避免新版 Codex CLI 调用不受支持的 codex-auto-review。"})

        if cfg.get("model_auto_compact_token_limit") or features.get("auto_compact") is True:
            warnings.append({"code": "compaction_enabled", "message": "中转站不支持上下文压缩，建议移除自动压缩配置并改用 78~80 轮 HANDOFF.md 交接。"})

        if cfg.get("disable_response_storage") is True or features.get("hide_reasoning") is True:
            warnings.append({"code": "history_or_reasoning_stripped", "message": "检测到关闭历史存储或折叠推理密文配置，易触发站方『推理缺失或上下文接续失败』，请保留完整历史与推理密文。"})

        if not str(cfg.get("model") or "").strip():
            info.append({"code": "model_unpinned", "message": "建议在 config.toml 顶层固定 model 字段，避免客户端自动切换模型触发『会话中途切换模型』未通过。"})

        env_key = str(provider_cfg.get("env_key") or "").strip()
        has_inline_bearer = bool(str(provider_cfg.get("experimental_bearer_token") or "").strip())
        if env_key:
            if not os.environ.get(env_key):
                errors.append({"code": "missing_env_key", "message": f"当前环境变量缺少 {env_key}（绝不打印密钥值），启动或恢复前请先在环境中注入。"})
            else:
                info.append({"code": "env_key_present", "message": f"环境变量 {env_key} 已就绪（值已隐藏）。"})
        elif has_inline_bearer:
            warnings.append({"code": "inline_bearer_token", "message": "检测到明文 experimental_bearer_token，建议改用 env_key 环境变量注入以防误提交或泄露。"})
        elif provider_cfg.get("requires_openai_auth") is False:
            errors.append({"code": "no_relay_credential", "message": f"[model_providers.{provider}] 未配置 env_key。"})
    elif config_exists:
        info.append({"code": "official_mode", "message": "当前 config.toml 未启用第三方 model_provider，处于官方账号模式（无需中转站 WebSocket/env_key 项）。"})

    agents_candidates = [home / "AGENTS.md"]
    if workdir:
        agents_candidates.append(pathlib.Path(workdir).expanduser().resolve() / "AGENTS.md")
    agents_handoff_installed = False
    for cand in agents_candidates:
        try:
            if cand.is_file() and "handoff.md" in cand.read_text(encoding="utf-8", errors="ignore").lower():
                agents_handoff_installed = True
                break
        except OSError:
            continue
    if is_relay and not agents_handoff_installed:
        warnings.append({"code": "missing_handoff_agents", "message": "未在 CODEX_HOME 或工作目录检测到包含 HANDOFF.md 交接规范的 AGENTS.md，建议参考 templates/AGENTS.pirten.md 安装。"})

    if workdir:
        wd_path = pathlib.Path(workdir).expanduser().resolve()
        copyleft = detect_copyleft_license(wd_path)
        if copyleft:
            warnings.append({
                "code": "copyleft_license_detected",
                "message": f"工作目录检测到 {copyleft} 开源许可代码，站方将判『开源许可限制，不予采用』且仍消耗额度，请改用本人有权授权或宽松许可项目。",
            })
        if check_dotenv_not_gitignored(wd_path):
            warnings.append({
                "code": "dotenv_not_gitignored",
                "message": "工作目录存在 .env 文件但未被 .gitignore 排除，易触发密钥泄露拦截；请将 .env 加入 .gitignore 并禁止工具读取。",
            })

    return {
        "mode": mode,
        "config_exists": config_exists,
        "model_provider": provider or "openai",
        "agents_handoff_installed": agents_handoff_installed,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "ok": len(errors) == 0,
        "strict_ok": len(errors) == 0 and len(warnings) == 0,
        "errors": errors,
        "warnings": warnings,
        "info": info,
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    """Read-only configuration & environment health check for Pirten / relay Codex setups (never prints secret values)."""
    payload = run_doctor_report(args.codex_home, workdir=getattr(args, "workdir", None))
    errors = payload["errors"]
    warnings = payload["warnings"]
    info = payload["info"]
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[DOCTOR] mode={payload['mode']} | provider={payload['model_provider']} | errors={len(errors)} | warnings={len(warnings)} | handoff_agents={payload['agents_handoff_installed']}")
        for item in errors:
            print(f"  [ERROR] {item['code']}: {item['message']}")
        for item in warnings:
            print(f"  [WARN]  {item['code']}: {item['message']}")
        for item in info:
            print(f"  [INFO]  {item['code']}: {item['message']}")
    if errors or (getattr(args, "strict", False) and warnings):
        return 2
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    sessions_dir = resolve_sessions_dir(args.codex_home)
    paths = find_all_by_thread_id(sessions_dir, args.thread_id)
    if not paths:
        out = {"found": False, "thread_id": args.thread_id, "sessions_dir": str(sessions_dir)}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else f"未找到 thread_id={args.thread_id}")
        return 4

    r = inspect_thread_paths(
        paths,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
        skip_subagent=args.skip_subagent,
        handoff_rounds=args.handoff_rounds,
        handoff_tokens=args.handoff_tokens,
        enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)),
        enforce_window_min=float(getattr(args, "enforce_window_min", 0.0) or 0.0),
    )
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(
            f"[{r['status']}] thread={r['thread_id']} (副本={r.get('duplicate_files', 1)}) | 用户={r['user_turns']}轮 | "
            f"助手={r['assistant_rounds']}轮({r['round_source']}) | 运行中={r['running']} | "
            f"中断={r['interrupted']} | 缺工具={r['missing_tool_count']}"
        )
        if r["reasons"]:
            print("原因:", "; ".join(r["reasons"]))
        print("建议:", r["advice"])

    if r.get("review_hold") and r["status"] in ("INTERRUPTED_RESUMABLE", "NEED_RESUME"):
        return 10
    if r["status"] == "OK":
        return 0
    if r["status"] == "RUNNING":
        return 6
    if r["status"] in ("SECRET_TAINTED", "UNRECOVERABLE", "SUBAGENT_SKIP", "ZERO_ROUND_SKIP"):
        return 3
    return 2


def cmd_unrecoverable(args: argparse.Namespace) -> int:
    """Inspect or selectively clear soft retry-cap entries in unrecoverable.json (never prints secrets/paths)."""
    data = load_unrecoverable(args.codex_home)
    action = args.unrec_action
    if action == "list":
        counts: dict[str, int] = {}
        items: list[dict[str, Any]] = []
        for tid, info in sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("marked_at") or 0.0), reverse=True):
            kind = _infer_unrecoverable_kind(info if isinstance(info, dict) else {})
            counts[kind] = counts.get(kind, 0) + 1
            items.append({
                "thread": _short_thread(tid),
                "kind": kind,
                "marked_str": str((info or {}).get("marked_str") or ""),
                "reason": str((info or {}).get("reason") or "")[:120],
            })
        payload = {"total": len(items), "counts_by_kind": counts, "items": items}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"unrecoverable 总数={len(items)} | 分类={counts}")
            for it in items:
                print(f"  - {it['thread']} [{it['kind']}] {it['marked_str']} | {it['reason']}")
        return 0
    if action == "clear-retry-caps":
        removed = []
        kept: dict[str, Any] = {}
        for tid, info in data.items():
            kind = _infer_unrecoverable_kind(info if isinstance(info, dict) else {})
            if kind == "retry_cap":
                removed.append(tid)
                clear_thread_retry(args.codex_home, tid)
            else:
                kept[tid] = info
        if removed:
            save_unrecoverable(args.codex_home, kept)
        payload = {"cleared_count": len(removed), "remaining_count": len(kept)}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"已清理 {len(removed)} 条 retry_cap 软黑名单记录，保留 {len(kept)} 条硬阻断记录。")
        return 0
    if action == "clear":
        tid = (args.thread_id or "").strip().lower()
        if not ROLLOUT_ID.fullmatch(tid):
            print("ERROR: 必须提供完整 36 位 thread_id。", file=sys.stderr)
            return 4
        matched_key = next((k for k in data.keys() if k.lower() == tid), None)
        if matched_key is None:
            print("未在 unrecoverable.json 中找到该线程。", file=sys.stderr)
            return 4
        kind = _infer_unrecoverable_kind(data.get(matched_key))
        if kind == "relay_secret" and not args.force:
            print("ERROR: 该线程为站方密钥拦截(relay_secret)，默认禁止解除（如确需强制解除请加 --force）。", file=sys.stderr)
            return 3
        del data[matched_key]
        save_unrecoverable(args.codex_home, data)
        clear_thread_retry(args.codex_home, matched_key)
        payload = {"cleared": True, "thread": _short_thread(tid), "kind": kind}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"已解除黑名单: {_short_thread(tid)} (kind={kind})")
        return 0
    return 4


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
    brk = load_breaker(args.codex_home, args.max_concurrency)
    if brk["state"] == "HALT_403":
        print(f"ABORT [HALT_403]: 全局 403/401 硬停机生效中，禁止续跑！原因: {brk.get('last_reason')}", file=sys.stderr)
        return 8
    if brk["state"] == "COOLDOWN_429":
        wait_left = max(0, int(float(brk.get("cooldown_until") or 0) - time.time()))
        print(f"ABORT [COOLDOWN_429]: 全局限流冷却中（剩余 {wait_left}s），请稍后再试。", file=sys.stderr)
        return 7

    sessions_dir = resolve_sessions_dir(args.codex_home)
    paths = find_all_by_thread_id(sessions_dir, args.thread_id)
    if not paths:
        print(f"ERROR: 在 {sessions_dir} 中找不到 thread_id={args.thread_id}，已拒绝执行（防误新开）。", file=sys.stderr)
        return 4

    # CLI 旧队列可能已过期。把检查到加锁、错峰等待之间的变动也视为占用。
    def snapshot(items: list[pathlib.Path]) -> dict[pathlib.Path, tuple[int, int]]:
        result = {}
        for item in items:
            st = item.stat()
            result[item] = (st.st_size, st.st_mtime_ns)
        return result

    try:
        initial_files = snapshot(paths)
    except OSError:
        print("SKIP: 会话文件正在变化，下次巡检再确认。", file=sys.stderr)
        return 6
    before = inspect_thread_paths(
        paths,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
        after_reboot=args.after_reboot,
        skip_subagent=args.skip_subagent,
        handoff_rounds=args.handoff_rounds,
        handoff_tokens=args.handoff_tokens,
        enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)),
        enforce_window_min=float(getattr(args, "enforce_window_min", 0.0) or 0.0),
    )
    if str(before.get("thread_id") or "").lower() != args.thread_id.strip().lower():
        print("SKIP: 记录内部 ID 与指定线程不一致，未启动 Codex。", file=sys.stderr)
        return 4
    if before["status"] == "RUNNING":
        print(f"ABORT [RUNNING]: thread_id={args.thread_id} 正在运行中（{before['running_reason']}），拒绝并发 resume！", file=sys.stderr)
        return 6
    if before.get("review_hold") and before["status"] not in ("SECRET_TAINTED", "UNRECOVERABLE", "ZERO_ROUND_SKIP", "SUBAGENT_SKIP"):
        print(f"SKIP [REVIEW]: {before['review_hold']}，禁止重复派发。", file=sys.stderr)
        return 10
    if before["status"] == "OK" and not args.force:
        print(
            f"SKIP [OK]: thread_id={before['thread_id']} 本地检查已达标"
            f"(用户={before['user_turns']}轮 助手={before['assistant_rounds']}轮)，已封存拒绝重复回补（如需强制续跑请加 --force）。"
        )
        return 0
    if before["status"] in ("SECRET_TAINTED", "UNRECOVERABLE", "SUBAGENT_SKIP", "ZERO_ROUND_SKIP"):
        print(f"ERROR [{before['status']}]: thread_id={args.thread_id} 不可续跑（{'; '.join(before['reasons'])}）。", file=sys.stderr)
        return 3

    if before["status"] != "OK":
        retry_map = load_thread_retry_map(args.codex_home)
        reason = resume_hold_reason(before, args, retry_state=retry_map.get(before["thread_id"].lower()))
        if reason:
            print(f"SKIP [REVIEW]: {reason}，本次未启动 Codex，请复核原会话。", file=sys.stderr)
            return 10

    # 启动前校验模型一致性：站方规则严禁会话中途切换模型（切换模型请新开会话）
    session_model = str(before.get("session_model") or "").strip()
    requested_model = str(getattr(args, "model", "") or "").strip()
    configured_model = get_configured_model(args.codex_home)
    effective_model = requested_model or configured_model
    if session_model and effective_model and session_model.lower() != effective_model.lower():
        print(
            f"SKIP [MODEL_MISMATCH]: 原会话模型={session_model}，本次目标模型={effective_model}；"
            "站方规则严禁会话中途切换模型（会导致未通过），请切回原模型再续跑或新开会话。",
            file=sys.stderr,
        )
        return 10

    codex_bin = args.codex_bin or shutil.which("codex")
    if not codex_bin:
        print("ERROR: 未找到 codex 可执行文件，请通过 --codex-bin 指定路径。", file=sys.stderr)
        return 5

    # 启动前预检 config.toml 声明的 env_key 环境变量是否存在（绝不打印密钥值）
    env_preview = os.environ.copy()
    if args.codex_home:
        env_preview["CODEX_HOME"] = str(resolve_codex_home(args.codex_home))
    missing_envs = find_missing_config_env_keys(args.codex_home, env_preview)
    if missing_envs:
        print(
            f"ERROR [ENV_MISSING]: config.toml 需要环境变量 {', '.join(missing_envs)}，但当前环境未设置！已拒绝启动 codex。",
            file=sys.stderr,
        )
        return 9

    locked, lock_err = acquire_thread_lock(args.codex_home, before["thread_id"])
    if not locked:
        print(f"ABORT [RUNNING]: thread_id={before['thread_id']} {lock_err}，跳过。", file=sys.stderr)
        return 6

    try:
        if args.jitter > 0:
            time.sleep(random.uniform(0.0, args.jitter))

        try:
            current_files = snapshot(find_all_by_thread_id(sessions_dir, args.thread_id))
        except OSError:
            current_files = {}
        if current_files != initial_files:
            print("SKIP: 排队期间会话已更新，放弃本次续跑。", file=sys.stderr)
            return 6
        brk_now = load_breaker(args.codex_home, args.max_concurrency)
        state = brk_now["state"]
        if state in ("HALT_403", "COOLDOWN_429"):
            print(f"ABORT [{state}]: 等待期间熔断器已触发，本次未启动 Codex。", file=sys.stderr)
            return 8 if state == "HALT_403" else 7
        tid = before["thread_id"].lower()
        live_procs = get_active_codex_processes()
        allowed = min(args.max_concurrency, int(brk_now.get("recommended_max_concurrency") or args.max_concurrency))
        reserved_this = active_resume_threads(args.codex_home)
        if tid not in reserved_this:
            print("SKIP: 线程锁已失效，放弃本次续跑。", file=sys.stderr)
            return 6
        if args.verified_only:
            reserved_all = active_resume_threads_all_accounts(args.codex_home)
            slot_recs = list_active_concurrency_slots(args.codex_home)
            if (
                occupied_slots(live_procs, reserved_all, slot_recs) > allowed
                or (args.max_resume_slots > 0 and len(reserved_this) > args.max_resume_slots)
            ):
                print("SKIP: 启动时已无并发余量。", file=sys.stderr)
                return 6
        if any(tid in proc.get("cmdline", "").lower() for proc in live_procs):
            print("SKIP: 排队期间线程已启动。", file=sys.stderr)
            return 6
        path = review_path(args.codex_home, tid)
        revision = before["review_revision"]
        verdict, hold = _read_review(path, tid, revision)
        if hold or verdict != before["site_verdict"]:
            print("SKIP: 复核结果已变化，本轮未启动。", file=sys.stderr)
            return 10
        # 无论是否 --verified-only，启动 codex 前一律先过全局硬并发闸门（OS 原子槽位 + 存活进程数双校验）
        slot_cap = allowed
        if args.max_resume_slots > 0:
            active_resume_slots_held = sum(
                1 for s in list_active_concurrency_slots(args.codex_home) if s.get("kind") == "resume"
            )
            if active_resume_slots_held >= args.max_resume_slots:
                print("SKIP: 启动时已达回补并行上限。", file=sys.stderr)
                return 6
        if len(live_procs) >= slot_cap:
            print("SKIP: 启动时存活 codex 进程已达并发上限。", file=sys.stderr)
            return 6
        slot_path, slot_err = acquire_concurrency_slot(
            args.codex_home,
            slot_cap,
            kind="resume",
            label=_short_thread(tid),
            thread_id=tid,
        )
        if not slot_path:
            print(f"SKIP: {slot_err}，本次未启动 Codex。", file=sys.stderr)
            return 6
        # Re-check external codex count after winning atomic slot to close any race with non-guard launches
        live_after_slot = get_active_codex_processes()
        if len(live_after_slot) >= slot_cap:
            release_concurrency_slot(slot_path)
            print("SKIP: 抢槽后复核存活 codex 进程已达并发上限。", file=sys.stderr)
            return 6
        worker_tmp: pathlib.Path | None = None
        try:
            if verdict == "interrupted":
                # A failed or interrupted worker may already have applied external effects.
                # Never retry the same approved snapshot automatically, including after reboot.
                try:
                    path.with_suffix("." + revision + ".used").touch(mode=0o600, exist_ok=False)
                except OSError:
                    print("SKIP: 该快照已尝试或无法安全登记。", file=sys.stderr)
                    return 10
            cwd = args.cwd or before.get("cwd") or os.getcwd()
            cmd = [codex_bin, "exec", "-C", cwd, "--skip-git-repo-check"]
            if requested_model:
                cmd.extend(["-m", requested_model])
            eff_effort = str(getattr(args, "reasoning_effort", "") or "").strip().lower()
            if eff_effort:
                cmd.extend(["-c", f'model_reasoning_effort="{eff_effort}"'])
            if not getattr(args, "allow_subagents", False):
                cmd.extend(["-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"])
            if not args.no_full_access and not args.verified_only:
                cmd.append("--dangerously-bypass-approvals-and-sandbox")
            cmd.extend(["resume", before["thread_id"], args.prompt])

            env = os.environ.copy()
            if args.codex_home:
                env["CODEX_HOME"] = str(resolve_codex_home(args.codex_home))
            worker_tmp = prepare_child_tmp_env(env, args.codex_home, cwd)

            print(
                f"[resume] 原地续跑 thread={before['thread_id']} "
                f"(当前 用户={before['user_turns']}轮 助手={before['assistant_rounds']}轮, timeout={args.timeout}s)"
            )
            child = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            update_concurrency_slot_pid(slot_path, int(child.pid))
            try:
                stdout, stderr = child.communicate(timeout=args.timeout)
                rc = int(child.returncode)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                print(f"\n[TIMEOUT] thread={before['thread_id']} 超过 {args.timeout}s 超时退出。", file=sys.stderr)
                return 2

            proc = subprocess.CompletedProcess(cmd, rc, stdout, stderr)
            err_text = extract_cli_error_text(proc.stdout, proc.stderr)
            # Relay output may contain credentials and task data. Never mirror it to cron logs.
            if proc.returncode:
                cli_err_kind = _classify_cli_failure(err_text)
                print(f"Codex 子进程退出码 {proc.returncode}（脱敏分类={cli_err_kind}），原始输出已隐藏。", file=sys.stderr)

            if proc.returncode != 0:
                after_fail: dict[str, Any] | None = None
                try:
                    bf = before.get("file")
                    if bf and pathlib.Path(bf).exists():
                        after_fail = inspect_rollout(pathlib.Path(bf), codex_home=args.codex_home, active_procs=[], unnamed_exec_count=0)
                except Exception:
                    after_fail = None
                if RE_CAPPED_100.search(err_text) or bool((after_fail or {}).get("capped_100")):
                    mark_unrecoverable(args.codex_home, before["thread_id"], "已达中转站单会话上限(80助手轮/95次调用)，永久封存跳过", kind="capped_100")
                    print(f"\n[CAPPED_SESSION] thread={before['thread_id']} 已达单会话上限(assistant_turns_limit/80轮/95次调用)，封存跳过不触发 429/403。", file=sys.stderr)
                    cur_rounds = max(int(before.get("assistant_rounds") or 0), int((after_fail or {}).get("assistant_rounds") or 0))
                    return 0 if cur_rounds >= effective_min_rounds(args.min_assistant_rounds) else 3
                if RE_INTERNAL_PROJECT_BLOCKED.search(err_text) or bool((after_fail or {}).get("internal_project_blocked")):
                    mark_unrecoverable(
                        args.codex_home,
                        before["thread_id"],
                        "中转站检测到企业内部项目/内网特征，已停止该会话并永久跳过",
                        kind="internal_project_blocked",
                    )
                    print(
                        f"\n[UNRECOVERABLE] thread={before['thread_id']} 命中「检测到企业内部项目」，已永久停用跳过，未触发全局 403 停机。",
                        file=sys.stderr,
                    )
                    return 3
                if RE_403_SESSION_BLOCKED.search(err_text) or bool((after_fail or {}).get("session_policy_blocked")):
                    mark_unrecoverable(
                        args.codex_home,
                        before["thread_id"],
                        "中转站 403 单会话安全策略屏蔽（不影响其他会话），永久跳过",
                        kind="session_policy_blocked",
                    )
                    print(
                        f"\n[UNRECOVERABLE] thread={before['thread_id']} 被中转站安全策略单独屏蔽（不影响其他会话），已标记跳过，未触发全局停机。",
                        file=sys.stderr,
                    )
                    return 3
                if RE_RELAY_SECRET_ERROR.search(err_text) or (
                    after_fail
                    and (
                        bool(after_fail.get("relay_secret_rejected"))
                        or int(after_fail.get("secret_hit_lines") or 0) > 0
                        or str(after_fail.get("status") or "") == "SECRET_TAINTED"
                    )
                ):
                    mark_unrecoverable(args.codex_home, before["thread_id"], "中转站密钥/认证头拦截，永久禁止续跑", kind="relay_secret")
                    print(f"\n[SECRET_TAINTED] thread={before['thread_id']} 被中转站密钥/认证头拦截，已永久封禁跳过。", file=sys.stderr)
                    return 3
                rollout_tail_err = str((after_fail or {}).get("tail_error") or "")
                if RE_403_401.search(err_text) and rollout_tail_err not in ("relay_secret", "session_blocked", "internal_project", "capped_100", "stream", "timeout", "cancelled"):
                    if RE_403_AUTO_REVIEW.search(err_text):
                        st = trip_403(args.codex_home, f"thread={before['thread_id']} 触发 403 自动审批被拒(codex-auto-review)")
                        print(
                            f"\n[HALT_403] 检测到 403 Codex 自动审批被拒！请在 config.toml 顶层设置 approvals_reviewer = \"user\" 后再解除停机。状态={st}",
                            file=sys.stderr,
                        )
                    else:
                        st = trip_403(args.codex_home, f"thread={before['thread_id']} 触发 403/401")
                        print(f"\n[HALT_403] 检测到 403/401！已触发全局硬停机。状态={st}", file=sys.stderr)
                    return 8
                if RE_429.search(err_text) and rollout_tail_err not in ("relay_secret", "session_blocked", "internal_project", "capped_100"):
                    sub_429 = classify_429_subtype(err_text)
                    st = trip_429(
                        args.codex_home,
                        f"thread={before['thread_id']} 触发 {sub_429}",
                        args.max_concurrency,
                        subtype=sub_429,
                    )
                    print(
                        f"\n[COOLDOWN_429] 检测到 {sub_429}！冷却至 {st.get('cooldown_until_str')}，"
                        f"建议并发自动降至 {st.get('recommended_max_concurrency')}。",
                        file=sys.stderr,
                    )
                    return 7
                if RE_MISSING_ENV.search(err_text):
                    m_env = RE_MISSING_ENV.search(err_text)
                    var_name = m_env.group(1) if m_env else "UNKNOWN"
                    print(
                        f"\n[ENV_MISSING] codex 报错缺少环境变量 {var_name}，本次未连通中转站！请通过进程环境变量传入（勿写入 prompt/文件）。",
                        file=sys.stderr,
                    )
                    return 9
                if RE_SUBAGENT_PARENT_REQUIRED.search(err_text):
                    mark_unrecoverable(
                        args.codex_home,
                        before["thread_id"],
                        "Codex multi-agent v2 子代理线程不可直接 resume（需先恢复父会话）",
                        kind="subagent_parent_required",
                    )
                    print(
                        f"\n[UNRECOVERABLE] thread={before['thread_id']} 为 multi-agent v2 子代理线程，Codex CLI 不支持直接 resume，已标记跳过。",
                        file=sys.stderr,
                    )
                    return 3
                if RE_REASONING_OR_CONTEXT_BROKEN.search(err_text):
                    mark_unrecoverable(
                        args.codex_home,
                        before["thread_id"],
                        "推理密文缺失或上下文接续失败（不可续跑，请新开会话）",
                        kind="reasoning_or_context_broken",
                    )
                    print(
                        f"\n[UNRECOVERABLE] thread={before['thread_id']} 触发推理缺失/上下文接续失败，已标记跳过，请新开会话。",
                        file=sys.stderr,
                    )
                    return 3
                if RE_UNRECOVERABLE_HISTORY.search(err_text):
                    mark_unrecoverable(args.codex_home, before["thread_id"], "中转站拒收不闭合工具调用历史", kind="missing_tool_history")
                    print(f"\n[UNRECOVERABLE] thread={before['thread_id']} 工具历史断裂不可续跑，已加入黑名单跳过。", file=sys.stderr)
                    return 3
            else:
                record_success(args.codex_home, args.max_concurrency)
        finally:
            cleanup_child_tmp_dir(worker_tmp)
            release_concurrency_slot(slot_path)
    finally:
        release_thread_lock(args.codex_home, before["thread_id"])

    # 0.177.4 每次 resume 可能写入全新 rollout 文件，必须按 thread_id 重新聚合全部副本复核
    after_paths = find_all_by_thread_id(sessions_dir, before["thread_id"]) or paths
    after = inspect_thread_paths(
        after_paths,
        codex_home=args.codex_home,
        min_user_turns=args.min_user_turns,
        min_assistant_rounds=args.min_assistant_rounds,
        active_grace_sec=args.active_grace_sec,
        enforce_min_rounds=bool(getattr(args, "enforce_min_rounds", False)),
        enforce_window_min=float(getattr(args, "enforce_window_min", 0.0) or 0.0),
    )
    print(
        f"\n[resume 完成] exit={proc.returncode} | 最新状态=[{after['status']}] "
        f"用户={after['user_turns']}轮 助手={after['assistant_rounds']}轮 "
        f"运行中={after['running']} 中断={after['interrupted']} 缺工具={after['missing_tool_count']}"
    )
    # 严禁粉饰失败与防空转死循环：
    # 1) 达到 OK 时清理重试计数；
    # 2) 未达到 OK 时（无论 codex exit=0 纯文字短回复还是非零报错），均记录本次回补尝试与时间戳：
    #    - 正常收尾短会话(NEED_RESUME)若 exit=0 且有效工具轮零增长，或累计短单补跑达到上限(默认 2)，立即熔断防空转刷用户轮数；
    #    - 任意会话连续无进展达到 max_retries_per_thread（默认 2）或累计非 OK 回补达到 max_total_resumes_per_thread（默认 3），
    #      一律自动标为 UNRECOVERABLE(retry_cap)，杜绝 watch 每分钟反复空重派同一会话。
    if after["status"] == "OK":
        clear_thread_retry(args.codex_home, before["thread_id"])
        return 0 if proc.returncode == 0 else 2

    progressed = after["assistant_rounds"] > before["assistant_rounds"]
    was_closed_short = before["status"] == "NEED_RESUME"
    st = record_thread_resume_attempt(
        args.codex_home,
        before["thread_id"],
        progressed=progressed,
        was_closed_short=was_closed_short,
    )
    max_no_prog = int(getattr(args, "max_retries_per_thread", 2) or 0)
    max_total = int(getattr(args, "max_total_resumes_per_thread", 3) or 0)
    max_short_total = min(max_total, 2) if max_total > 0 else 2

    trip_reason = ""
    if was_closed_short and proc.returncode == 0 and not progressed:
        trip_reason = (
            f"已闭合短会话回补正常退出但有效工具轮零增长"
            f"({before['assistant_rounds']}->{after['assistant_rounds']})，自动熔断跳过防空转"
        )
    elif max_no_prog > 0 and not progressed and st["no_progress"] >= max_no_prog:
        trip_reason = (
            f"连续 {st['no_progress']} 次回补无进展(exit={proc.returncode}, "
            f"rounds={before['assistant_rounds']}->{after['assistant_rounds']})，自动熔断跳过防死循环"
        )
    elif was_closed_short and st["short_attempts"] >= max_short_total:
        trip_reason = (
            f"已闭合短会话累计回补 {st['short_attempts']} 次仍未达标"
            f"(rounds={after['assistant_rounds']})，自动熔断跳过防刷用户轮数"
        )
    elif max_total > 0 and st["total_attempts"] >= max_total:
        trip_reason = (
            f"同一会话累计回补 {st['total_attempts']} 次仍未达标"
            f"(rounds={after['assistant_rounds']})，自动熔断跳过防死循环"
        )

    if trip_reason:
        mark_unrecoverable(
            args.codex_home,
            before["thread_id"],
            trip_reason,
            kind="retry_cap",
        )
        print(
            f"\n[UNRECOVERABLE] thread={before['thread_id']} {trip_reason}",
            file=sys.stderr,
        )
        return 3
    return 2


def add_resume_filters(parser: argparse.ArgumentParser, *, planning: bool) -> None:
    parser.add_argument("--verified-only", action="store_true",
                        help="仅允许已按完整线程号核实的未完工中断，同一快照最多尝试一次")
    parser.add_argument("--only-under-target", action="store_true",
                        help="仅放行本地轮数与 API 估计均低于有效下限的会话，其他候选转复核")
    parser.add_argument("--interrupted-only", action="store_true",
                        help="只恢复检测到中断的任务；缺工具结果、末轮限流转复核")
    parser.add_argument("--allow-fresh-short-min", type=float, default=0.0,
                        help="在 --interrupted-only 下，允许额外救回最近 N 分钟内刚正常收尾且严格不足 15 轮的新鲜短会话（0=关闭，绝不降级缺工具/429保护或挖旧单）")
    parser.add_argument("--allow-under-floor-429-rescue", action="store_true",
                        help="在 --interrupted-only 下，允许在冷却后自动救回严格 <15 轮、无缺工具且因 429 限流断流的未达标会话（仍严格拦截 >=15 轮已可能豁免会话及缺工具会话）")
    parser.add_argument("--allow-under-floor-missing-tool-trial", action="store_true",
                        help="在 --interrupted-only 下，允许对严格 <15 轮且已冷却的尾部缺工具中断单做最低优先级 1 次原地试救（>=15 轮仍严禁放行；若中转站拒收立刻标 UNRECOVERABLE 绝不重复试）")
    parser.add_argument("--resume-cooldown-sec", type=float, default=0.0,
                        help="同一会话回补未达标后的最小冷却秒数（0=不冷却；watch 调度默认 180s 防每分钟空重试）")
    parser.add_argument("--finish-grace-sec", type=float, default=0.0,
                        help="正常收尾短会话刚结束后的结算宽限秒数（0=不宽限；watch 调度默认 60s 防刚落盘就误重派）")
    if planning:
        parser.add_argument("--audit-only", action="store_true",
                            help="只报告，不分配回补槽位，dispatch_resume_queue 恒为空")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="中转站 Codex CLI (0.177.4+) 高并发 & 云端重启自愈守护脚本")
    p.add_argument("--codex-home", default=None, help="指定持久化 CODEX_HOME 目录（云端强烈建议放持久化挂载卷）")
    p.add_argument("--account", default=None, help="可选：指定已注册账号的 account_id 或 label（如 primary / acc2）")
    p.add_argument("--no-account-isolation", action="store_true", help="关闭按当前密钥指纹自动路由到隔离账号目录")
    p.add_argument("--min-user-turns", type=int, default=1, help="本地 Codex 回合下限（默认 1），不代表站方认定的用户消息数")
    p.add_argument("--min-assistant-rounds", type=int, default=15, help="助手轮数参考目标（默认 15；为防触发机械凑轮风控，自动判定下限恒封顶在 15 轮）")
    p.add_argument("--enforce-min-rounds", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--enforce-window-min", type=float, default=0.0, help=argparse.SUPPRESS)
    p.add_argument("--max-concurrency", type=int, default=20, help="总并发槽位上限（默认 20，回补与新开共享）")
    p.add_argument("--active-grace-sec", type=int, default=300, help="未名新建进程静默保护秒数（默认 300s）")
    p.add_argument("--handoff-rounds", type=int, default=DEFAULT_HANDOFF_ROUNDS, help="触发 HANDOFF.md 交接预警的轮数阈值（默认 68，适配单会话 80 助手轮 / 95 次调用上限，0 表示关闭）")
    p.add_argument("--handoff-tokens", type=int, default=DEFAULT_HANDOFF_TOKENS, help="触发 HANDOFF.md 交接预警的输入上下文 Token 阈值（默认 180000，0 表示关闭）")
    p.add_argument("--skip-subagent", action="store_true", help="可选：跳过纯 subagent 线程（默认关闭，因中转站同样对子代理 thread_id 判分且可 resume 救活）")

    sub = p.add_subparsers(dest="command", required=True)

    ps = sub.add_parser("scan", help="扫描最近 N 小时的全部旧会话")
    ps.add_argument("--hours", type=float, default=24.0, help="回溯小时数（默认 24，0 表示全部）")
    ps.add_argument("--only-unqualified", action="store_true", help="仅显示未达标、进行中或被掐断的会话")
    ps.add_argument("--skip-running", action="store_true", help="跳过正在运行中的会话")
    ps.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ps.set_defaults(func=cmd_scan)

    pp = sub.add_parser("plan", help="计算当前并发槽位：优先回补队列 + 剩余可新开槽位 + 熔断状态")
    pp.add_argument("--hours", type=float, default=24.0, help="扫描待回补会话的小时窗口（默认 24）")
    add_resume_filters(pp, planning=True)
    pp.add_argument("--max-resume-slots", type=int, default=0, help="回补最大并行槽位数（0=不限；设为 2~4 可保证高/低并发下正常新任务与回补稳定并行，互不饿死）")
    pp.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pp.add_argument("--audit-summary", action="store_true",
                    help="仅诊断，跳过解析缓存，返回脱敏 JSON 及窗口内外副本差异，不分配回补")
    pp.set_defaults(func=cmd_plan)

    prec = sub.add_parser("recover", help="云端电脑重启后一键灾后恢复：清理旧 boot_id 僵尸锁并输出保守冷启动救活队列")
    prec.add_argument("--hours", type=float, default=24.0, help="扫描待救活会话的小时窗口（默认 24）")
    prec.add_argument("--reboot-warmup-concurrency", type=int, default=5, help="重启后首批冷启动并发上限（默认 5，防重启瞬间 20 路齐发撞 429）")
    add_resume_filters(prec, planning=True)
    prec.add_argument("--max-resume-slots", type=int, default=0, help="回补最大并行槽位数（0=不限）")
    prec.add_argument("--json", action="store_true", help="输出结构化 JSON")
    prec.set_defaults(func=cmd_recover)

    review = sub.add_parser("record-review", help="按完整线程号或精确 response_id 记录已核对的站方结论，不发起回补")
    review.add_argument("thread_id", nargs="?", default=None, help="完整 36 位线程号（与 --response-id 二选一）")
    review.add_argument("--response-id", default=None, help="按 token_usage_record.payload.response_id 精确反查唯一完整线程号（与 thread_id 二选一）")
    review.add_argument("--verdict", choices=VERDICTS, required=True)
    review.add_argument("--unfinished", action="store_true", help="原任务确有待办，且已核实中断及操作安全")
    review.set_defaults(func=cmd_record_review)

    pfr = sub.add_parser("find-response", help="按 token_usage_record.payload.response_id 精确反查本地唯一完整线程号（只读）")
    pfr.add_argument("response_id", help="精确 response_id（不支持前缀匹配）")
    pfr.add_argument("--json", action="store_true", help="输出脱敏结构化 JSON")
    pfr.set_defaults(func=cmd_find_response)

    pdoc = sub.add_parser("doctor", help="只读体检 config.toml（WebSocket / approvals_reviewer / env_key / HANDOFF AGENTS.md）")
    pdoc.add_argument("--workdir", default=None, help="可选：同时检查项目根目录下的 AGENTS.md")
    pdoc.add_argument("--strict", action="store_true", help="严格模式：存在告警项时也返回退出码 2")
    pdoc.add_argument("--json", action="store_true", help="输出结构化 JSON（绝不回显密钥值）")
    pdoc.set_defaults(func=cmd_doctor)

    pc = sub.add_parser("check", help="检查单个 thread_id（0=合格 2=需回补 3=染毒/不可恢复 4=未找到 6=运行中）")
    pc.add_argument("thread_id", help="目标 Codex 会话的 thread_id")
    pc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pc.set_defaults(func=cmd_check)

    pb = sub.add_parser("breaker", help="查看、触发或重置全局 429/403 熔断器")
    pb.add_argument("--reset", action="store_true", help="人工处理完毕后重置熔断器并恢复并发上限")
    pb.add_argument("--trip-429", action="store_true", help="外部检测到 429 时触发全局限流冷却与降速")
    pb.add_argument("--trip-403", action="store_true", help="外部检测到 403/401 时触发全局硬停机")
    pb.add_argument("--reason", default="", help="触发原因说明")
    pb.add_argument("--json", action="store_true", help="输出结构化 JSON（默认即输出 JSON）")
    pb.set_defaults(func=cmd_breaker)

    pun = sub.add_parser("unrecoverable", help="查看或按分类清理 unrecoverable.json 黑名单（仅清理软 retry_cap，保留硬阻断）")
    unsub = pun.add_subparsers(dest="unrec_action", required=True)
    pun_list = unsub.add_parser("list", help="脱敏列出全部黑名单及分类统计")
    pun_list.add_argument("--json", action="store_true", help="输出脱敏结构化 JSON")
    pun_clr_rc = unsub.add_parser("clear-retry-caps", help="仅清理连续无进展失败(retry_cap)软黑名单，保留 100上限/密钥/工具断裂硬阻断")
    pun_clr_rc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pun_clr = unsub.add_parser("clear", help="按完整 36 位 thread_id 解除单条黑名单")
    pun_clr.add_argument("thread_id", help="完整 36 位 thread_id")
    pun_clr.add_argument("--force", action="store_true", help="允许解除 relay_secret 条目（谨慎使用）")
    pun_clr.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pun.set_defaults(func=cmd_unrecoverable)

    pr = sub.add_parser("resume", help="原子锁 + 熔断校验 + 0.177.4 兼容原地回补")
    add_resume_filters(pr, planning=False)
    pr.add_argument("--max-resume-slots", type=int, default=4,
                    help="核实模式启动前再检查本机恢复锁上限（默认 4，0 仅受总并发限制）")
    pr.add_argument("thread_id", help="必须存在的旧会话 thread_id")
    pr.add_argument("--prompt", required=True, help="续跑的真实工程/测试/验收提示词")
    pr.add_argument("--cwd", default=None, help="工作目录（默认自动沿用原会话 cwd）")
    pr.add_argument("--codex-bin", default=None, help="codex 可执行文件路径（默认从 PATH 查找）")
    pr.add_argument("--model", default="", help="可选：显式指定续跑模型（须与原会话模型一致，透传 -m 避免被 config.toml 默认模型覆盖或误拦截）")
    pr.add_argument("--reasoning-effort", default="", help="可选：显式指定续跑推理档位（如 ultra，透传 -c model_reasoning_effort=...）")
    pr.add_argument("--timeout", type=int, default=1800, help="单次执行总超时秒数（默认 1800s）")
    pr.add_argument("--jitter", type=float, default=2.5, help="启动前随机错峰抖动上限秒数（默认 2.5s）")
    pr.add_argument("--after-reboot", action="store_true", help="云端刚重启时使用，忽略旧机 90s 假热写入保护")
    pr.add_argument("--max-retries-per-thread", type=int, default=2, help="同一会话连续无进展回补多少次后自动拉黑 UNRECOVERABLE（默认 2，含 exit=0 纯文字空回复）")
    pr.add_argument("--max-total-resumes-per-thread", type=int, default=3, help="同一会话累计未达标回补总次数上限（默认 3；已闭合短单最多 2 次，零进展 1 次即停）")
    pr.add_argument("--force", action="store_true", help="强制续跑已达标(OK)会话（默认拦截防重复回补已合格会话）")
    pr.add_argument("--no-full-access", action="store_true", help="不附加 --dangerously-bypass-approvals-and-sandbox")
    pr.add_argument("--allow-subagents", action="store_true", help="允许 Codex 内部调用 spawn_agent 派生子代理（默认强制关闭以防短线程拉低通过率）")
    pr.set_defaults(func=cmd_resume)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.min_assistant_rounds < 1:
        parser.error("--min-assistant-rounds 必须为正整数")
    if args.handoff_rounds < 0 or args.handoff_tokens < 0:
        parser.error("--handoff-rounds 与 --handoff-tokens 不能为负数")
    if getattr(args, "verified_only", False):
        args.interrupted_only = True
        if args.max_concurrency < 1 or args.max_resume_slots < 0:
            parser.error("总并发需大于 0，回补槽位上限不能为负")
    if getattr(args, "force", False) and (args.only_under_target or args.interrupted_only):
        parser.error("队列过滤模式不可与 --force 同时使用")
    try:
        acct = resolve_effective_codex_home(
            args.codex_home,
            os.environ,
            auto_create=False,
            account_selector=getattr(args, "account", None),
            disable_isolation=getattr(args, "no_account_isolation", False),
        )
    except (KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4
    args.codex_home = acct["effective_home"]
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
